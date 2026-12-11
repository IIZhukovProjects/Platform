"""Encrypted monitoring installation state; no transport or evaluation logic."""

import json
from sqlalchemy import Column, ForeignKey, Table, Text, select, insert, update
from platform_backend.infrastructure.database import metadata
from platform_backend.common.errors import DomainError
from .models import MonitoringConfiguration
from .reconcile import allows_host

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
    if zone and zone.ingestionMode == 'available-site' and zone.recovery:
        result[zone.recovery.vpsId] = 'recovery'
    return result


class MonitoringRepository:
    def __init__(self, store):
        self.store = store

    def list(self):
        with self.store.engine.connect() as c:
            return [MonitoringConfiguration.model_validate_json(v) for v in c.scalars(select(monitoring.c.payload))]

    def get(self, zone):
        return next((v for v in self.list() if v.zoneId == zone), None)

    def credentials(self, zone):
        with self.store.engine.connect() as c:
            value = c.scalar(select(monitoring.c.credential).where(monitoring.c.zone_id == zone))
        if value is None:
            raise DomainError("not_found", "Monitoring is not configured")
        return self.store.decrypt(value)

    def save(self, zone, host, project, revision, token, chat, api_hosts=()):
        from secrets import token_urlsafe
        with self.store.engine.begin() as c:
            if c.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
            query = select(monitoring).where(monitoring.c.zone_id == zone)
            if c.dialect.name == "postgresql":
                # Also serialize the first insert, when there is no row to lock.
                c.exec_driver_sql("SELECT pg_advisory_xact_lock(721424)")
            other = c.scalar(select(monitoring.c.zone_id).where(monitoring.c.zone_id != zone))
            if other is not None:
                raise DomainError("conflict", "Global native monitoring is already configured for another zone")
            previous = c.execute(query).mappings().first()
            if previous and json.loads(previous["payload"])["vpsId"] != host:
                raise DomainError("conflict", "Monitoring VPS cannot be changed in place")
            generation = json.loads(previous["payload"])["generation"] if previous else 0
            if generation != revision:
                raise DomainError("conflict", "Monitoring configuration changed")
            delivery = {k: v for k, v in json.loads(previous['payload']).items()
                        if k.startswith('telegram') and k != 'telegramConfigured'} if previous else {}
            config = MonitoringConfiguration(zoneId=zone, vpsId=host, platformProjectId=project, platformApiVpsIds=list(api_hosts), generation=generation + 1, **delivery)
            if telegram_sites(c, config).get(host) == 'recovery':
                raise DomainError('conflict', 'Monitoring primary and recovery must use different VPS')
            credential = self.store.decrypt(previous["credential"]) if previous else {"webPassword": token_urlsafe(32)}
            import bcrypt
            credential.setdefault("webPasswordHash", bcrypt.hashpw(credential["webPassword"].encode(), bcrypt.gensalt(rounds=10)).decode())
            credential.setdefault("metricsToken", token_urlsafe(32))
            credential.update(token=token, chatId=chat)
            values = dict(payload=config.model_dump_json(), credential=self.store.encrypt(credential))
            if previous:
                c.execute(update(monitoring).where(monitoring.c.zone_id == zone).values(**values))
            else:
                c.execute(insert(monitoring).values(zone_id=zone, **values))
            return config


    def disable(self, zone, revision):
        with self.store.engine.begin() as c:
            if c.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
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
            c.execute(update(monitoring).where(monitoring.c.zone_id == zone).values(payload=config.model_dump_json()))
            return config

    def set_telegram(self, zone, enabled, revision, actor):
        """Change delivery independently of collection and enqueue atomically."""
        with self.store.engine.begin() as c:
            if c.dialect.name == 'sqlite':
                c.exec_driver_sql('BEGIN IMMEDIATE')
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
            config.telegramRevision += 1
            config.telegramError = None
            config.telegramSiteRevisions = {}
            config.telegramSiteErrors = {}
            c.execute(update(monitoring).where(monitoring.c.zone_id == zone)
                      .values(payload=config.model_dump_json()))
            for host, site in telegram_sites(c, config).items():
                if not allows_host(self.store, host):
                    raise DomainError('unavailable', 'Monitoring VPS is outside reconciliation scope')
                self.store.enqueue(host, 'observability.telegram-delivery',
                    {'zoneId': zone, 'revision': config.telegramRevision, 'site': site},
                    f'{zone}:{config.telegramRevision}', connection=c,
                    actor=actor if actor.session_id else None)
            return config

    def telegram_result(self, zone, revision, error=None, *, host=None):
        with self.store.engine.begin() as c:
            if c.dialect.name == 'sqlite':
                c.exec_driver_sql('BEGIN IMMEDIATE')
            query = select(monitoring.c.payload).where(monitoring.c.zone_id == zone)
            if c.dialect.name == 'postgresql':
                query = query.with_for_update()
            raw = c.scalar(query)
            if raw is None:
                return False
            config = MonitoringConfiguration.model_validate_json(raw)
            if config.telegramRevision != revision:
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
                      .values(payload=config.model_dump_json()))
            return True

    def reconcile(self, zone, revision):
        with self.store.engine.begin() as c:
            if c.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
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
            c.execute(update(monitoring).where(monitoring.c.zone_id == zone).values(payload=config.model_dump_json()))
            return config

    def desired_catalog(self, zone, digest):
        """Monotonic desired revision fences older inventory across replicas."""
        with self.store.engine.begin() as c:
            if c.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
            query = select(monitoring.c.payload).where(monitoring.c.zone_id == zone)
            if c.dialect.name == "postgresql":
                query = query.with_for_update()
            config = MonitoringConfiguration.model_validate_json(c.scalar(query))
            if config.catalogDigest != digest:
                config.generation += int(config.catalogDigest is not None)
                config.catalogDigest = digest
                c.execute(update(monitoring).where(monitoring.c.zone_id == zone).values(payload=config.model_dump_json()))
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
        fanout = zones.fanout_endpoints(zone)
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
