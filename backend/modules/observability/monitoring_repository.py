"""Encrypted monitoring installation state; no transport or evaluation logic."""

import json
import re
from contextlib import nullcontext

from sqlalchemy import Column, ForeignKey, Table, Text, select, insert, update
from platform_backend.infrastructure.database import metadata
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.repository import audit, jobs
from .models import MonitoringConfiguration
from .monitoring_tokens import validate_reference
from .reconcile import allows_host
from . import recovery_staging

monitoring = Table(
    "observability_monitoring", metadata,
    Column("zone_id", ForeignKey("observability_zones.id"), primary_key=True),
    Column("payload", Text, nullable=False),
    Column("credential", Text, nullable=False),
)


def telegram_sites(connection, config):
    from .repository import zones
    from .models import ObservabilityZone
    raw = connection.scalar(select(zones.c.payload).where(zones.c.id == config.zoneId))
    zone = ObservabilityZone.model_validate_json(raw) if raw else None
    result = {config.vpsId: 'primary'}
    if (zone and zone.ingestionMode == 'available-site' and zone.recovery
            and not recovery_staging.storage_recovery_only(connection, config.zoneId)):
        result[zone.recovery.vpsId] = 'recovery'
    return result


def telegram_pause_confirmed(connection, config):
    targets = telegram_sites(connection, config)
    revision = config.telegramRevision
    if all(config.telegramSiteRevisions.get(target) == revision for target in targets):
        return True
    if len(targets) != 1 or config.telegramSiteRevisions:
        return False

    # Older single-site releases recorded an applied revision and the successful
    # native command receipt before they stored per-site acknowledgement fields.
    host, site = next(iter(targets.items()))
    rows = connection.execute(select(jobs.c.id, jobs.c.input, jobs.c.result).where(
        jobs.c.host_id == host,
        jobs.c.kind == "observability.telegram-delivery",
        jobs.c.status == "succeeded",
        jobs.c.idempotency.endswith(f":{config.zoneId}:{revision}", autoescape=True),
    )).mappings()
    for row in rows:
        try:
            request, result = json.loads(row["input"]), json.loads(row["result"])
        except (ValueError, TypeError):
            continue
        if not isinstance(request, dict) or not isinstance(result, dict):
            continue
        if (request.get("zoneId") == config.zoneId and request.get("revision") == revision
                and request.get("site", "primary") == site and result.get("revision") == revision
                and result.get("telegramEnabled") is False and result.get("commandId") == row["id"]):
            return True
    return False


def monitoring_payload(config):
    # Legacy rows must stay readable by workers that predate references.
    return config.model_dump_json(exclude_none=True)


def new_telegram_revision(config):
    config.telegramRevision += 1
    config.telegramError = None
    config.telegramSiteRevisions = {}
    config.telegramSiteErrors = {}


def central_reconcile(config):
    config.hostCollectorGeneration = config.hostCollectorGeneration or config.generation
    config.generation += 1


class MonitoringRepository:
    def __init__(self, store):
        self.store = store

    def list(self):
        with self.store.engine.connect() as c:
            return [MonitoringConfiguration.model_validate_json(v) for v in c.scalars(select(monitoring.c.payload))]

    def get(self, zone, *, connection=None):
        with (nullcontext(connection) if connection is not None else self.store.engine.connect()) as current:
            raw = current.scalar(select(monitoring.c.payload).where(monitoring.c.zone_id == zone))
        return MonitoringConfiguration.model_validate_json(raw) if raw is not None else None

    def credentials(self, zone):
        with self.store.engine.connect() as c:
            value = c.scalar(select(monitoring.c.credential).where(monitoring.c.zone_id == zone))
        if value is None:
            raise DomainError("not_found", "Monitoring is not configured")
        return self.store.decrypt(value)

    def save(self, zone, host, project, revision, token, chat, api_hosts=(), *, token_reference=None, actor=None):
        from secrets import token_urlsafe
        if (token is None) == (token_reference is None):
            raise DomainError("invalid_input", "Provide exactly one Telegram token source")
        if token_reference is not None and actor is None:
            raise DomainError("forbidden", "Telegram token references require an authorized actor")
        with self.store.engine.begin() as c:
            recovery_staging.require_native_monitoring_writable(c, zone)
            query = select(monitoring).where(monitoring.c.zone_id == zone)
            if c.dialect.name == "postgresql":
                if token_reference is not None:
                    c.exec_driver_sql("SELECT pg_advisory_xact_lock(721411)")
                # Also serialize the first insert, when there is no row to lock.
                c.exec_driver_sql("SELECT pg_advisory_xact_lock(721424)")
                query = query.with_for_update()
            other = c.scalar(select(monitoring.c.zone_id).where(monitoring.c.zone_id != zone))
            if other is not None:
                raise DomainError("conflict", "Global native monitoring is already configured for another zone")
            previous = c.execute(query).mappings().first()
            old = MonitoringConfiguration.model_validate_json(previous["payload"]) if previous else None
            if old and old.vpsId != host:
                raise DomainError("conflict", "Monitoring VPS cannot be changed in place")
            generation = old.generation if old else 0
            if generation != revision:
                raise DomainError("conflict", "Monitoring configuration changed")
            preserve_chat = chat is None
            if preserve_chat and (
                not token_reference or not old or old.telegramEnabled or old.telegramError
                or not old.telegramRevision or old.telegramAppliedRevision != old.telegramRevision
                or old.platformProjectId != project or old.platformApiVpsIds != list(api_hosts)
            ):
                raise DomainError("conflict", "Keeping the existing chat requires confirmed pause and unchanged monitoring settings")
            if preserve_chat and not telegram_pause_confirmed(c, old):
                raise DomainError("conflict", "Every monitoring site must confirm the Telegram pause")
            delivery = {k: v for k, v in old.model_dump().items()
                        if k.startswith("telegram") and k not in {
                            "telegramConfigured", "telegramTokenSecretRef", "telegramSecretVersion",
                        }} if old else {}
            version = None
            if token_reference is not None:
                version = validate_reference(c, actor, project, token_reference).currentVersion
                if old is None:
                    delivery["telegramEnabled"] = False
            else:
                delivery.pop("telegramEnablePendingRevision", None)
            config = MonitoringConfiguration(
                zoneId=zone, vpsId=host, platformProjectId=project, platformApiVpsIds=list(api_hosts),
                generation=generation + 1, telegramTokenSecretRef=token_reference,
                telegramSecretVersion=version, enabled=old.enabled if old and token_reference else True,
                **delivery,
            )
            if preserve_chat:
                config.hostCollectorGeneration = old.hostCollectorGeneration or old.generation
                config.catalogDigest = old.catalogDigest
            if old and config.telegramEnabled and not old.telegramEnablePendingRevision and (
                old.telegramTokenSecretRef != token_reference or old.telegramSecretVersion != version
            ):
                new_telegram_revision(config)
            if telegram_sites(c, config).get(host) == 'recovery':
                raise DomainError('conflict', 'Monitoring primary and recovery must use different VPS')
            credential = self.store.decrypt(previous["credential"]) if previous else {"webPassword": token_urlsafe(32)}
            import bcrypt
            credential.setdefault("webPasswordHash", bcrypt.hashpw(credential["webPassword"].encode(), bcrypt.gensalt(rounds=10)).decode())
            credential.setdefault("metricsToken", token_urlsafe(32))
            if preserve_chat:
                existing_chat = credential.get("chatId")
                if not isinstance(existing_chat, str) or not re.fullmatch(r"-?[1-9][0-9]{0,19}", existing_chat):
                    raise DomainError("conflict", "The existing Telegram chat is unavailable")
            else:
                credential["chatId"] = chat
            if token_reference is None:
                credential["token"] = token
            elif not preserve_chat:
                credential.pop("token", None)
            # A paused, reference-only update preserves the existing encrypted
            # record for rollback. Reference-mode rendering resolves only the
            # managed secret and never uses the legacy credential.
            values = dict(payload=monitoring_payload(config), credential=self.store.encrypt(credential))
            if previous:
                c.execute(update(monitoring).where(monitoring.c.zone_id == zone).values(**values))
            else:
                c.execute(insert(monitoring).values(zone_id=zone, **values))
            if actor is not None:
                audit(self.store, host, "observability.monitoring.configure", actor=actor.user_id,
                      details={"zoneId": zone, "generation": config.generation,
                               "source": "project-secret" if token_reference else "encrypted-value",
                               **({"credentialRef": token_reference} if token_reference else {})},
                      connection=c)
            return config


    def disable(self, zone, revision):
        with self.store.engine.begin() as c:
            recovery_staging.require_native_monitoring_writable(c, zone)
            query = select(monitoring.c.payload).where(monitoring.c.zone_id == zone)
            if c.dialect.name == "postgresql":
                query = query.with_for_update()
            value = c.scalar(query)
            if value is None:
                raise DomainError("not_found", "Monitoring is not configured")
            config = MonitoringConfiguration.model_validate_json(value)
            if config.generation != revision:
                raise DomainError("conflict", "Monitoring configuration changed")
            config.enabled = False
            config.generation += 1
            config.hostCollectorGeneration = None
            c.execute(update(monitoring).where(monitoring.c.zone_id == zone).values(payload=monitoring_payload(config)))
            return config

    def set_telegram(self, zone, enabled, revision, actor):
        """Change delivery independently of collection and enqueue atomically."""
        with self.store.engine.begin() as c:
            recovery_staging.require_native_monitoring_writable(c, zone)
            query = select(monitoring.c.payload).where(monitoring.c.zone_id == zone)
            if c.dialect.name == 'postgresql':
                query = query.with_for_update()
            raw = c.scalar(query)
            if raw is None:
                raise DomainError('not_found', 'Monitoring is not configured')
            config = MonitoringConfiguration.model_validate_json(raw)
            if config.telegramRevision != revision:
                raise DomainError('revision_mismatch', 'Notification settings changed')
            config.telegramEnabled = enabled
            new_telegram_revision(config)
            config.telegramEnablePendingRevision = (
                config.telegramRevision if enabled and config.telegramTokenSecretRef else None
            )
            c.execute(update(monitoring).where(monitoring.c.zone_id == zone)
                      .values(payload=monitoring_payload(config)))
            for host, site in telegram_sites(c, config).items():
                if not allows_host(self.store, host):
                    raise DomainError('unavailable', 'Monitoring VPS is outside reconciliation scope')
                self.store.enqueue(host, 'observability.telegram-delivery',
                    {'zoneId': zone, 'revision': config.telegramRevision, 'site': site},
                    f'{zone}:{config.telegramRevision}', connection=c,
                    actor=actor if actor.session_id else None)
            return config

    def authorize_telegram_enable(self, zone, revision):
        """Only the live-authorized delivery job may release a reference enable."""
        with self.store.engine.begin() as c:
            recovery_staging.lock_placement(c)
            if recovery_staging.storage_recovery_only(c, zone):
                return False
            query = select(monitoring.c.payload).where(monitoring.c.zone_id == zone)
            if c.dialect.name == "postgresql":
                query = query.with_for_update()
            raw = c.scalar(query)
            if raw is None:
                return False
            config = MonitoringConfiguration.model_validate_json(raw)
            if config.telegramRevision != revision or not config.telegramEnabled or not config.telegramTokenSecretRef:
                return False
            if config.telegramEnablePendingRevision == revision:
                config.telegramEnablePendingRevision = None
                central_reconcile(config)
                c.execute(update(monitoring).where(monitoring.c.zone_id == zone)
                          .values(payload=monitoring_payload(config)))
            return True

    def telegram_result(self, zone, revision, error=None, *, host=None, generation=None):
        with self.store.engine.begin() as c:
            recovery_staging.lock_placement(c)
            if recovery_staging.storage_recovery_only(c, zone):
                return False
            query = select(monitoring.c.payload).where(monitoring.c.zone_id == zone)
            if c.dialect.name == 'postgresql':
                query = query.with_for_update()
            raw = c.scalar(query)
            if raw is None:
                return False
            config = MonitoringConfiguration.model_validate_json(raw)
            if config.telegramRevision != revision or (generation is not None and config.generation != generation):
                return False
            targets = telegram_sites(c, config)
            host = host or config.vpsId
            if host not in targets:
                return False
            if error is None:
                config.telegramSiteRevisions[host] = revision
                config.telegramSiteErrors.pop(host, None)
            else:
                config.telegramSiteErrors[host] = error
            config.telegramError = next(iter(config.telegramSiteErrors.values()), None)
            if all(config.telegramSiteRevisions.get(target) == revision for target in targets):
                config.telegramAppliedRevision = revision
            c.execute(update(monitoring).where(monitoring.c.zone_id == zone)
                      .values(payload=monitoring_payload(config)))
            return True

    def desired_telegram_version(self, config, version):
        """Fence a rotation or loss of authority on the central bundles only."""
        with self.store.engine.begin() as c:
            recovery_staging.lock_placement(c)
            if recovery_staging.storage_recovery_only(c, config.zoneId):
                return None
            query = select(monitoring.c.payload).where(monitoring.c.zone_id == config.zoneId)
            if c.dialect.name == "postgresql":
                query = query.with_for_update()
            current = MonitoringConfiguration.model_validate_json(c.scalar(query))
            if (current.generation, current.telegramRevision) != (config.generation, config.telegramRevision):
                return current
            if current.telegramSecretVersion != version:
                current.telegramSecretVersion = version
                central_reconcile(current)
                new_telegram_revision(current)
                c.execute(update(monitoring).where(monitoring.c.zone_id == current.zoneId)
                          .values(payload=monitoring_payload(current)))
            return current

    def reconcile(self, zone, revision):
        with self.store.engine.begin() as c:
            recovery_staging.require_native_monitoring_writable(c, zone)
            query = select(monitoring.c.payload).where(monitoring.c.zone_id == zone)
            if c.dialect.name == "postgresql":
                query = query.with_for_update()
            value = c.scalar(query)
            if value is None:
                raise DomainError("not_found", "Monitoring is not configured")
            config = MonitoringConfiguration.model_validate_json(value)
            if config.generation != revision:
                raise DomainError("conflict", "Monitoring configuration changed")
            config.generation += 1
            config.hostCollectorGeneration = None
            c.execute(update(monitoring).where(monitoring.c.zone_id == zone).values(payload=monitoring_payload(config)))
            return config

    def desired_catalog(self, zone, digest):
        """Monotonic desired revision fences older inventory across replicas."""
        with self.store.engine.begin() as c:
            recovery_staging.lock_placement(c)
            if recovery_staging.storage_recovery_only(c, zone):
                return None
            query = select(monitoring.c.payload).where(monitoring.c.zone_id == zone)
            if c.dialect.name == "postgresql":
                query = query.with_for_update()
            config = MonitoringConfiguration.model_validate_json(c.scalar(query))
            if config.catalogDigest != digest:
                if config.catalogDigest is not None:
                    config.generation += 1
                    config.hostCollectorGeneration = None
                config.catalogDigest = digest
                c.execute(update(monitoring).where(monitoring.c.zone_id == zone).values(payload=monitoring_payload(config)))
            return config

    def catalog(self, zone):
        """Authoritative desired workloads, not Docker port/name guesses."""
        from platform_backend.modules.projects.repository import ProjectRepository
        from platform_backend.modules.delivery.repository import DeliveryRepository
        projects = ProjectRepository(self.store.engine)
        project_rows = {p.id: p for p in projects.all("projects", observability_zone_id=zone)}
        apps = {a.id: a for a in projects.all("applications") if a.projectId in project_rows}
        environments = {e.id: e for e in projects.all("environments") if e.applicationId in apps}
        services = {s.id: s for s in projects.all("services") if s.applicationId in apps}
        workloads = []
        with DeliveryRepository(self.store.engine).transaction() as delivery:
            states = delivery.all_environments()
        for state in states:
            environment = environments.get(state["id"])
            if environment is None or not state["active"]:
                continue
            app = apps[environment.applicationId]
            for instance in state["active"]["instances"]:
                service = services.get(instance["serviceId"])
                labels = {
                    "platform_project_id": app.projectId, "platform_application_id": app.id,
                    "platform_environment_id": environment.id, "platform_environment": environment.kind,
                    "platform_service_id": instance["serviceId"], "platform_instance_id": instance["id"],
                    "project": project_rows[app.projectId].name, "application": app.name, "service_name": service.key if service else instance["component"],
                }
                workloads.append({
                    "instanceId": instance["id"], "vpsId": instance["vpsId"],
                    "address": instance["ip"], "port": instance["port"],
                    "healthPath": instance.get("healthPath", "/" if instance["component"] == "frontend" else "/readyz"),
                    "labels": labels,
                })
        hosts = [{"id": h["id"], "name": h["name"], "address": h["mesh_ip"]}
                 for h in self.store.list_hosts() if h["status"] == "ready" and h["mesh_ip"]]
        from .host_relay_repository import HostRelayRepository
        relayed = HostRelayRepository(self.store).active_hosts()
        for host in hosts:
            if host['id'] in relayed:
                host['metricsTransport'] = 'icmp'
        from platform_backend.modules.traffic.repository import TrafficRepository
        public = []
        for pool in TrafficRepository(self.store).all():
            backends = {backend.id: backend for backend in pool.spec.backends}
            for route in pool.spec.routes:
                backend = backends[route.backendPoolId]
                if backend.projectId not in project_rows or route.pathPrefix != "/":
                    continue
                labels = {"platform_project_id": backend.projectId, "platform_application_id": backend.applicationId,
                          "platform_environment_id": backend.environmentId, "platform_service_id": backend.serviceId,
                          "project": project_rows[backend.projectId].name, "probe_module": "http_s3" if "s3" in backend.id else "http_public", "service_name": services[backend.serviceId].key if backend.serviceId in services else backend.id, "application": apps[backend.applicationId].name if backend.applicationId in apps else "Platform"}
                public.append({"targets": [("https" if route.tls != "disabled" else "http") + "://" + route.hostname + "/"], "labels": labels})
        config = self.get(zone)
        core_app = next((app for app in apps.values() if config and app.projectId == config.platformProjectId), None)
        core_environment = next((env for env in environments.values() if core_app and env.applicationId == core_app.id and env.kind == "prod"), None)
        core_labels = {"platform_project_id": config.platformProjectId, "project": project_rows[config.platformProjectId].name,
                       "platform_application_id": core_app.id, "application": core_app.name} if config and core_app and config.platformProjectId in project_rows else {}
        if core_environment:
            core_labels.update(platform_environment_id=core_environment.id, platform_environment=core_environment.kind)
        from .repository import ZoneRepository, ingestion_port
        zones = ZoneRepository(self.store)
        sites = sorted(zones.deployment_records(zone), key=lambda row: row['site'] != 'primary')
        site = next((row for row in sites if row["site"] == "primary"), None)
        gateway = {"address": site["mesh_ip"], "port": ingestion_port(site["id"])} if site else None
        # A storage-only replica is not a native monitoring or Alertmanager site.
        fanout = [] if recovery_staging.is_staged(self.store, zone) else zones.fanout_endpoints(zone)
        centrals = []
        if config and site:
            host = self.store.host(config.vpsId)
            if host and host['mesh_ip']:
                centrals.append(dict(site='primary', vpsId=config.vpsId, address=host['mesh_ip'],
                    gateway=f"http://{site['mesh_ip']}:{ingestion_port(site['id'])}"))
            if fanout:
                recovery = next(row for row in sites if row['site'] == 'recovery')
                centrals.append(dict(site='recovery', vpsId=recovery['host_id'], address=recovery['mesh_ip'], gateway=fanout[1]))
        if self.store.config.public_url.startswith("https://"):
            platform = next((p for p in project_rows.values() if p.slug == "platform"), None)
            public.append({"targets": [self.store.config.public_url + "/readyz"], "labels": {"service_name": "platform-api", **core_labels, **({"platform_project_id": platform.id} if platform else {})}})
        return {"coreLabels": core_labels, "gateway": gateway, "fanoutEndpoints": fanout, "centralSites": centrals, "hosts": hosts, "workloads": sorted(workloads, key=lambda w: w["instanceId"]), "public": sorted(public, key=lambda p: p["targets"]), "projects": sorted([{"id": p.id, "name": p.name} for p in project_rows.values()], key=lambda p: p["id"])}
