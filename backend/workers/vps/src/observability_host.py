"""Install a standalone host collector through the existing agent."""

import hashlib
import json
import time
from types import SimpleNamespace

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.infrastructure.execution import checkpoint
from platform_backend.modules.identity.repository import IdentityRepository
from platform_backend.modules.observability.repository import (
    HOST_BUNDLE_VERSION,
    INGEST_BUNDLE_VERSION,
    CollectorRepository,
    ZoneRepository,
    ingestion_port,
)
from platform_backend.modules.vps.service import active_host
from platform_backend.modules.observability.service import scoped_job
from platform_backend.modules.observability import recovery_staging

from .observability_collector import VOLUME, fanout, render_collector


@scoped_job
def configure_host_collector(store, job):
    request = json.loads(job["input"])
    record = CollectorRepository(store).get(job["host_id"])
    if (
        not record
        or record["job_id"] != job["id"]
        or record["generation"] != request["generation"]
    ):
        return {"superseded": True}
    with store.engine.begin() as connection:
        recovery_staging.lock_placement(connection)
        if recovery_staging.collector_paused(connection, record['zone_id'], job['host_id']):
            return recovery_staging.staged_operation(record['zone_id'])
    actor_id = request["requestedBy"]
    if actor_id != "service:control":
        IdentityRepository(store.engine).principal(actor_id).require(
            "observability.zone.manage"
        )
    host, _ = active_host(store, job["host_id"])
    digest = hashlib.sha256(
        (record["zone_id"] + ":" + host["id"]).encode()
    ).hexdigest()[:24]
    node = SimpleNamespace(instanceId="obs-host-" + digest, vpsId=host["id"])
    context = SimpleNamespace(
        job={**job, "generation": record["generation"]},
        check=checkpoint,
    )
    agents = AgentTasks(store)
    if not request["enabled"]:
        agents.call(node, "stop", {}, context, "stop-collector")
        return {"enabled": False, "queueRetained": True}
    from platform_backend.modules.observability.host_relay_repository import HostRelayRepository
    relayed = host['id'] in HostRelayRepository(store).active_hosts()
    zones = ZoneRepository(store)
    sites = zones.deployment_records(record["zone_id"])
    endpoint = None
    for site in sites:
        operation = store.get_job(site["job_id"])
        if zones.applied_version(site, operation) >= INGEST_BUNDLE_VERSION:
            try:
                gateway, _ = active_host(store, site["host_id"])
            except DomainError:
                continue
            if gateway["mesh_ip"] == site["mesh_ip"]:
                endpoint = site
                break
    if endpoint is None:
        raise DomainError("unavailable", "No deployed observability gateway")
    collector, config = render_collector(
        zones.signing_key(record["zone_id"]),
        host["id"],
        host["mesh_ip"],
        ingestion_port(endpoint["id"]),
        43190,
    )
    if any(site["site"] == "recovery" and site["host_id"] == host["id"] for site in sites):
        collector["mem_limit"] = "512m"
    settings = json.loads(config)
    if relayed:
        # Keep journald/Docker log cursors and durable queues. Only host counters
        # switch to the authenticated management channel after first acceptance.
        settings['receivers'].pop('hostmetrics', None)
        settings['service']['pipelines'].pop('metrics', None)
    settings["exporters"]["otlphttp"]["endpoint"] = (
        f"http://{endpoint['mesh_ip']}:{ingestion_port(endpoint['id'])}"
    )
    endpoints = zones.fanout_endpoints(record['zone_id'])
    if endpoints:
        fanout(settings, endpoints)
    bundle = {
        "services": {
            "host-collector": collector,
            "readiness": {
                "image": "busybox:1.37.0",
                "command": ["sleep", "infinity"],
                "network_mode": "host",
                "restart": "unless-stopped",
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "healthcheck": {
                    "test": [
                        "CMD",
                        "wget",
                        "-q",
                        "-O",
                        "/dev/null",
                        f"http://{host['mesh_ip']}:43190/",
                    ],
                    "interval": "5s",
                    "timeout": "3s",
                    "retries": 12,
                },
            },
        },
    }
    agents.call(
        node,
        "apply",
        {
            "files": {
                "compose.json": json.dumps(bundle),
                "collector.json": json.dumps(settings),
            },
            "directories": [VOLUME],
            "groupWritableDirectories": [VOLUME],
        },
        context,
        "install-collector",
        feature="bundle-group-writable-directories",
    )
    deadline = time.monotonic() + 180
    attempt = 0
    while time.monotonic() < deadline:
        checkpoint()
        state = agents.call(
            node, "inspect", {}, context, f"inspect-collector-{attempt}"
        )
        services = {item["service"]: item for item in state["services"]}
        if (
            services.get("host-collector", {}).get("state") == "running"
            and services.get("readiness", {}).get("health") == "healthy"
        ):
            return {"enabled": True, "bundleVersion": HOST_BUNDLE_VERSION,
                    'fanoutEnabled': bool(endpoints),
                    'transport': 'icmp' if relayed else 'wireguard'}
        attempt += 1
        time.sleep(3)
    raise DomainError("unavailable", "VPS collector did not become ready")
