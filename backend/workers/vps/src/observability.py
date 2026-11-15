"""Apply one zone site using the VPS agent's fenced Compose task API."""

import json
import time
from types import SimpleNamespace

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.infrastructure.execution import checkpoint
from platform_backend.modules.observability.repository import (
    BUNDLE_VERSION,
    ZoneRepository,
    grafana_port,
    ingestion_port,
)
from platform_backend.modules.vps.service import active_host

from .observability_bundle import JOURNAL_VOLUME, SERVICES, VOLUMES, render_bundle
from .observability_collector import VOLUME as COLLECTOR_VOLUME


def deploy_zone_site(store, job):
    request = json.loads(job["input"])
    zone_id, site = request["zoneId"], request["site"]
    repository = ZoneRepository(store)
    records = repository.deployment_records(zone_id)
    record = next((row for row in records if row["site"] == site), None)
    host, _ = active_host(store, job["host_id"])
    if (
        record is None
        or record["job_id"] != job["id"]
        or record["host_id"] != host["id"]
        or record["mesh_ip"] != host["mesh_ip"]
    ):
        raise DomainError("conflict", "Observability placement changed")
    replica = next((row for row in records if row["site"] != site), None)
    peer = (replica["mesh_ip"], ingestion_port(replica["id"])) if replica else None
    directories = [*VOLUMES, JOURNAL_VOLUME]
    directories.append(COLLECTOR_VOLUME)
    port = grafana_port(record["id"])
    password = store.decrypt(record["credential"])["password"]
    grafana_url = (
        store.config.grafana_url
        if site == "primary" and repository.one(zone_id).name == store.config.grafana_zone_name
        else None
    )
    node = SimpleNamespace(instanceId=f"{zone_id}-{site}", vpsId=host["id"])
    context = SimpleNamespace(
        job={**job, "generation": record["generation"]}, check=checkpoint
    )
    agent = AgentTasks(store)
    agent.call(
        node,
        "apply",
        {
            "files": render_bundle(
                record["mesh_ip"],
                port,
                password,
                ingestion_port(record["id"]),
                repository.signing_key(zone_id),
                peer=peer,
                host_id=host["id"],
                grafana_url=grafana_url,
            ),
            "directories": directories,
            "groupWritableDirectories": [COLLECTOR_VOLUME],
        },
        context,
        "apply-observability",
        feature="bundle-group-writable-directories",
    )
    deadline = time.monotonic() + 180
    attempt = 0
    while time.monotonic() < deadline:
        checkpoint()
        result = agent.call(
            node, "inspect", {}, context, f"inspect-observability-{attempt}"
        )
        running = {
            service["service"]
            for service in result["services"]
            if service["state"] == "running"
        }
        healthy = any(
            service["service"] == "readiness" and service["health"] == "healthy"
            for service in result["services"]
        )
        if SERVICES | {"host-collector"} <= running and healthy:
            return {
                "zoneId": zone_id,
                "site": site,
                "storage": "local",
                "bundleVersion": BUNDLE_VERSION,
                "receiptCopies": 2 if peer else 1,
            }
        attempt += 1
        time.sleep(3)
    raise DomainError("unavailable", "Observability stack did not become ready")
