"""Reconcile authoritative monitoring inventory through existing VPS task lanes."""

import hashlib
import json
from types import SimpleNamespace

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.infrastructure.execution import checkpoint
from platform_backend.modules.observability.monitoring_tokens import (
    current_version,
    reference_delivery_enabled,
    reveal_token,
)
from platform_backend.modules.observability.recovery_staging import (
    is_staged,
    staged_operation,
)
from platform_backend.modules.observability.repository import (
    CollectorRepository,
    MonitoringRepository,
    ZoneRepository,
    ingestion_port,
)
from platform_backend.modules.observability.service import (
    allows_host,
    reconcile_disabled,
    scoped_job,
)
from platform_backend.modules.vps.service import active_host

from .monitoring_bundle import DIRECTORIES, VERSION, render_monitoring
from .monitoring_logs import VOLUME, configured_image, render_logs
from .observability_collector import collector_policy, fanout, render_collector

KIND = "observability.monitoring"
HOST_KIND = "observability.monitoring-host"


def catalog_digest(catalog):
    return hashlib.sha256(json.dumps(catalog, sort_keys=True).encode()).hexdigest()


def schedule_monitoring(store):
    if reconcile_disabled(store):
        return
    # Also retries the handoff if the collector ran before the final site's job
    # result committed. The collector's own queue/job CAS prevents duplicate work.
    zones = ZoneRepository(store)
    collectors = CollectorRepository(store)
    for zone in zones.list():
        if zones.fanout_endpoints(zone.id):
            staged_sites = (
                {row["host_id"] for row in zones.deployment_records(zone.id)}
                if is_staged(store, zone.id)
                else None
            )
            for record in collectors.list(zone.id):
                host_id = record["host_id"]
                if allows_host(store, host_id) and (
                    staged_sites is None or host_id in staged_sites
                ):
                    collectors.prepare_fanout(record)
    repository = MonitoringRepository(store)
    for config in repository.list():
        if is_staged(store, config.zoneId):
            continue
        if reference_delivery_enabled(config):
            version = current_version(store, config)
            if version != config.telegramSecretVersion:
                config = repository.desired_telegram_version(config, version)
                if config is None:
                    continue
        catalog = repository.catalog(config.zoneId)
        digest = catalog_digest(catalog)
        if config.catalogDigest != digest:
            config = repository.desired_catalog(config.zoneId, digest)
            if config is None:
                continue
        host_generation = (
            getattr(config, "hostCollectorGeneration", None) or config.generation
        )
        host_key = f"{config.zoneId}:{host_generation}:{VERSION}:{digest}"
        key = f"{config.zoneId}:{config.generation}:{VERSION}:{digest}"
        from platform_backend.modules.observability.collector_retirement import (
            host_retiring,
        )
        for host in catalog["hosts"]:
            if host_retiring(store, host["id"]):
                continue
            if not allows_host(store, host["id"]):
                continue
            if not store.has_pending_job(host["id"], HOST_KIND):
                store.enqueue(
                    host["id"],
                    HOST_KIND,
                    {
                        "zoneId": config.zoneId,
                        "generation": host_generation,
                        "catalog": digest,
                    },
                    host_key,
                )
        for central in catalog.get("centralSites") or [{"vpsId": config.vpsId}]:
            if not allows_host(store, central["vpsId"]):
                continue
            if not store.has_pending_job(central["vpsId"], KIND):
                store.enqueue(
                    central["vpsId"],
                    KIND,
                    {
                        "zoneId": config.zoneId,
                        "generation": config.generation,
                        "catalog": digest,
                    },
                    key,
                )


def render_host(
    node,
    catalog,
    key,
    gateway,
    platform_project,
    otlp_port,
    password_hash,
    *,
    image,
    collector_profile=None,
):
    host_workloads = [w for w in catalog["workloads"] if w["vpsId"] == node["id"]]
    endpoints = catalog.get("fanoutEndpoints", [])
    files, logs = render_logs(
        key,
        node,
        gateway,
        catalog["projects"],
        host_workloads,
        platform_project,
        catalog.get("coreLabels"),
        image=image,
        endpoints=endpoints,
        collector_profile=collector_profile,
    )
    metrics, body = render_collector(
        key,
        node["id"],
        node["mesh_ip"],
        otlp_port,
        19465,
        workloads=host_workloads,
        platform_project=platform_project,
        platform_labels=catalog.get("coreLabels"),
        pull=True,
        collector_profile=collector_profile,
    )
    settings = json.loads(body)
    if any(
        h["id"] == node["id"] and h.get("metricsTransport") == "icmp"
        for h in catalog.get("hosts", [])
    ):
        # Host counters now arrive through ICMP; keep container metrics/logs.
        settings["receivers"].pop("hostmetrics", None)
        for pipeline in settings["service"]["pipelines"].values():
            pipeline["receivers"] = [
                name for name in pipeline["receivers"] if name != "hostmetrics"
            ]
        settings["service"]["pipelines"].pop("metrics", None)
        settings["processors"].pop("batch/host", None)
    # Alloy owns container logs; do not replay raw Docker/journald history here.
    settings["service"]["pipelines"].pop("logs", None)
    for receiver in ("journald", "filelog/docker"):
        settings["receivers"].pop(receiver, None)
    # The existing host collector already owns the default localhost:8888.
    settings["service"]["telemetry"] = {
        "metrics": {
            "readers": [
                {
                    "pull": {
                        "exporter": {"prometheus": {"host": "127.0.0.1", "port": 19467}}
                    }
                }
            ]
        }
    }
    settings["extensions"]["basicauth/metrics"] = {
        "htpasswd": {"inline": "platform:" + password_hash}
    }
    settings["service"]["extensions"].append("basicauth/metrics")
    settings["exporters"]["prometheus"]["auth"] = {"authenticator": "basicauth/metrics"}
    # This pull collector complements the installed host collector. Existing
    # OTLP host series remain authoritative for Platform's VPS widgets.
    settings["exporters"]["otlphttp"]["endpoint"] = gateway
    if "metrics" in settings["service"]["pipelines"]:
        settings["service"]["pipelines"]["metrics"]["exporters"] = [
            "prometheus",
            "otlphttp",
        ]
    settings["processors"]["memory_limiter"]["limit_mib"] = 128
    settings["receivers"]["prometheus/log-forwarder"] = {
        "config": {
            "scrape_configs": [
                {
                    "job_name": "platform-log-forwarder",
                    "scrape_interval": "30s",
                    "static_configs": [{"targets": ["127.0.0.1:19466"]}],
                    "metric_relabel_configs": [
                        {
                            "source_labels": ["__name__"],
                            "regex": "up|loki_write_(sent_entries|dropped_entries|batch_retries)_total|prometheus_sd_refresh_failures_total",
                            "action": "keep",
                        }
                    ],
                }
            ]
        }
    }
    settings["processors"]["resource/log-forwarder"] = {
        "attributes": [
            {"key": "platform.vps.id", "value": node["id"], "action": "upsert"},
            {
                "key": "service.name",
                "value": "platform-log-forwarder",
                "action": "upsert",
            },
            {"key": "service.instance.id", "value": node["id"], "action": "upsert"},
        ]
    }
    settings["service"]["pipelines"]["metrics/log-forwarder"] = {
        "receivers": ["prometheus/log-forwarder"],
        "processors": ["memory_limiter", "resource/log-forwarder", "batch"],
        "exporters": ["prometheus"],
    }
    if endpoints:
        fanout(settings, endpoints)
    metrics["mem_limit"] = "192m"
    metrics["volumes"] = [
        v.replace("volume-host-collector", "volume-metrics") for v in metrics["volumes"]
    ]
    files["collector.json"] = json.dumps(settings)
    logs["networks"] = ["monitoring"]
    files["compose.json"] = json.dumps(
        {
            "services": {"metrics": metrics, "logs": logs},
            "networks": {
                "monitoring": {
                    "driver": "bridge",
                    "driver_opts": {"com.docker.network.driver.mtu": "1000"},
                }
            },
        }
    )
    directories = (VOLUME, "volume-metrics")
    return files, directories


@scoped_job
def apply_monitoring(store, job, *, host=False):
    request = json.loads(job["input"])
    if is_staged(store, request["zoneId"], before_execution=True):
        return staged_operation(request["zoneId"])
    repository = MonitoringRepository(store)
    config = repository.get(request["zoneId"])
    if config is None:
        return {"superseded": True}
    generation = (
        (getattr(config, "hostCollectorGeneration", None) or config.generation)
        if host
        else config.generation
    )
    if generation != request["generation"]:
        return {"superseded": True}
    catalog = repository.catalog(config.zoneId)
    if request["catalog"] != catalog_digest(catalog):
        return {"superseded": True}
    node, _ = active_host(store, job["host_id"])
    zones = ZoneRepository(store)
    site = next(
        row
        for row in zones.deployment_records(config.zoneId)
        if row["site"] == "primary"
    )
    gateway = f"http://{site['mesh_ip']}:{ingestion_port(site['id'])}"
    key = zones.signing_key(config.zoneId)
    manages_telegram_reference = False
    telegram_error = None
    if host:
        platform_project = (
            config.platformProjectId
            if node["id"] in config.platformApiVpsIds or node["id"] == site["host_id"]
            else None
        )
        image = configured_image(store.config)
        profile = collector_policy(store.state_dir, config.zoneId, node["id"])
        if profile and profile.project_ids:
            # The normal catalog deliberately omits slugs. Recheck the stable
            # identity independently of potentially renamed project titles.
            from platform_backend.modules.projects.repository import ProjectRepository

            projects = ProjectRepository(store.engine).all(
                "projects", observability_zone_id=config.zoneId
            )
            profile.require_projects(
                [{"id": p.id, "name": p.name, "slug": p.slug} for p in projects]
            )
        files, directories = render_host(
            node,
            catalog,
            key,
            gateway,
            platform_project,
            ingestion_port(site["id"]),
            repository.credentials(config.zoneId)["webPasswordHash"],
            image=image,
            collector_profile=profile,
        )
        instance = (
            "obs-mon-host-"
            + hashlib.sha256((config.zoneId + node["id"]).encode()).hexdigest()[:24]
        )
    else:
        central = next(
            (
                item
                for item in catalog.get("centralSites", [])
                if item["vpsId"] == node["id"]
            ),
            None,
        )
        if node["id"] != config.vpsId and central is None:
            return {"superseded": True}
        if central:
            gateway = central["gateway"]
        credentials = repository.credentials(config.zoneId)
        telegram_enabled = config.telegramEnabled
        if config.telegramTokenSecretRef:
            manages_telegram_reference = reference_delivery_enabled(config)
            credentials["token"] = ""
            if manages_telegram_reference:
                if current_version(store, config) != config.telegramSecretVersion:
                    return {"superseded": True}
                try:
                    credentials["token"] = reveal_token(store, config)
                except DomainError:
                    telegram_error = "TELEGRAM_CREDENTIAL_UNAVAILABLE"
            telegram_enabled = manages_telegram_reference and telegram_error is None
        files = render_monitoring(
            node["mesh_ip"],
            gateway,
            key,
            config,
            credentials,
            catalog,
            site=central["site"] if central else "primary",
            host_id=node["id"],
            telegram_enabled=telegram_enabled,
        )
        directories = DIRECTORIES
        instance = "obs-mon-" + config.zoneId
        if central and central["site"] != "primary":
            instance += "-" + central["site"]
    action = "apply" if config.enabled else "stop"

    # Generation is the ordinary queue fence; this resource does not own any
    # VPN/native network state or restart unrelated containers.
    def check():
        checkpoint()
        if (
            host
            and profile
            and collector_policy(store.state_dir, config.zoneId, node["id"]) != profile
        ):
            raise DomainError("conflict", "Collector profile changed before dispatch")
        if not host and config.telegramTokenSecretRef:
            current = repository.get(config.zoneId)
            if (
                (current.generation, current.telegramRevision)
                != (generation, config.telegramRevision)
                or manages_telegram_reference
                and current_version(store, config) != config.telegramSecretVersion
            ):
                raise DomainError(
                    "conflict", "Native Telegram configuration changed before dispatch"
                )

    context = SimpleNamespace(job={**job, "generation": generation}, check=check)
    payload = {"files": files, "directories": list(directories), "groupWritableDirectories": list(directories)}
    if host:
        from platform_backend.modules.observability.site_migration_images import (
            host_bundle,
        )
        payload = host_bundle(store, job, config.zoneId, payload)
        if '_nativeGeneration' in payload:
            context.job['generation'] = payload.pop('_nativeGeneration')
    try:
        AgentTasks(store).call(
            SimpleNamespace(instanceId=instance, vpsId=node["id"]),
            action,
            payload,
            context,
            "apply-monitoring",
            feature="bundle-group-writable-directories",
        )
    except Exception as error:
        if manages_telegram_reference:
            repository.telegram_result(
                config.zoneId,
                config.telegramRevision,
                type(error).__name__,
                host=node["id"],
                generation=generation,
            )
        raise
    if manages_telegram_reference:
        repository.telegram_result(
            config.zoneId,
            config.telegramRevision,
            telegram_error,
            host=node["id"],
            generation=generation,
        )
    return {
        "zoneId": config.zoneId,
        "generation": generation,
        "catalog": request["catalog"],
        "instanceId": instance,
    }
