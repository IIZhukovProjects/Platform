"""Apply one zone site using the VPS agent's fenced Compose task API."""

import json
import time
from types import SimpleNamespace

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.infrastructure.execution import checkpoint
from platform_backend.modules.observability.repository import (
    BUNDLE_VERSION,
    CollectorRepository,
    ZoneRepository,
    grafana_port,
    ingestion_port,
)
from platform_backend.modules.observability.service import scoped_job
from platform_backend.modules.vps.service import active_host

from .observability_bundle import (
    JOURNAL_VOLUME,
    SERVICES,
    VOLUMES,
    journal_policy,
    render_bundle,
)
from .observability_collector import VOLUME as COLLECTOR_VOLUME
from .observability_host import (
    read_metrics_policy,
    scoped_metrics_policy,
    scoped_sidecars,
    verify_sidecar_writers,
)
from .observability_profile import INTERVAL, collector_policy


@scoped_job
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
    zone = repository.one(zone_id)
    existing_collector = CollectorRepository(store).get(host["id"])
    external_collector = (
        zone.ingestionMode == "available-site"
        and existing_collector
        and existing_collector["enabled"]
        and existing_collector["zone_id"] == zone_id
    )
    endpoints = repository.fanout_endpoints(zone_id, applying_site=site)
    directories = [*VOLUMES, JOURNAL_VOLUME]
    directories.append(COLLECTOR_VOLUME)
    port = grafana_port(record["id"])
    password = store.decrypt(record["credential"])["password"]
    grafana_url = (
        store.config.grafana_url
        if zone.name == store.config.grafana_zone_name
        else None
    )
    node = SimpleNamespace(instanceId=f"{zone_id}-{site}", vpsId=host["id"])
    context = SimpleNamespace(
        job={**job, "generation": record["generation"]}, check=checkpoint
    )
    try:
        limits = journal_policy(store.state_dir, zone_id, site, host["id"])
    except (OSError, ValueError, RecursionError):
        raise DomainError(
            "invalid_input", "Unreadable scoped OTLP journal policy"
        ) from None
    profile, direct, policy = None, (), None
    zone_key = repository.signing_key(zone_id)
    if not external_collector:
        profile = collector_policy(store.state_dir, zone_id, host["id"])
    if site == "primary":
        identity = {"zone_id": zone_id, "host_id": host["id"]}

        def host_policy():
            return scoped_metrics_policy(
                identity, read_metrics_policy(store.state_dir, identity)
            )

        policy = host_policy()
        if policy is None and "directMetricsPilot" in repository.applied_result(
            record, job
        ):
            raise DomainError(
                "conflict", "Previously adopted primary collector policy is missing"
            )
        if policy is not None:
            if (
                external_collector
                or not profile
                or policy["collectionIntervalSeconds"] != INTERVAL
                or zone.ingestionMode != "available-site"
            ):
                raise DomainError(
                    "conflict", "Primary pilot requires the scoped embedded collector"
                )
            targets = scoped_sidecars(
                store, zone_id, host["id"], records, endpoints, embedded_primary=True
            )

            def verify_scope():
                checkpoint()
                current = repository.deployment_records(zone_id)
                routes = repository.fanout_endpoints(zone_id, applying_site=site)
                if (
                    current != records
                    or routes != endpoints
                    or scoped_sidecars(
                        store,
                        zone_id,
                        host["id"],
                        current,
                        routes,
                        embedded_primary=True,
                    )
                    != targets
                    or CollectorRepository(store).get(host["id"]) != existing_collector
                    or collector_policy(store.state_dir, zone_id, host["id"]) != profile
                    or host_policy() != policy
                    or repository.signing_key(zone_id) != zone_key
                ):
                    raise DomainError("conflict", "Primary collector scope changed")

            context.check = verify_scope
            if policy["direct"]:
                direct = targets
                verify_sidecar_writers(direct, zone_key, host["id"], verify_scope)
            verify_scope()
    agent = AgentTasks(store)
    from platform_backend.modules.observability.site_migration_images import (
        owned_proof,
        pin,
    )
    migration_images = owned_proof(store, job, zone_id, site)
    def migration_bundle(value):
        return pin(value, migration_images) if migration_images is not None else value
    agent.call(
        node,
        "apply",
        migration_bundle({
            "files": render_bundle(
                record["mesh_ip"],
                port,
                password,
                ingestion_port(record["id"]),
                zone_key,
                peer=peer,
                host_id=None if external_collector else host["id"],
                grafana_url=grafana_url,
                ingestion_mode=zone.ingestionMode,
                endpoints=endpoints,
                resource_profile=site,
                signal_limits=limits,
                collector_profile=profile,
                direct_metrics=direct,
                primary_pilot=policy is not None,
            ),
            "directories": directories,
            "groupWritableDirectories": [COLLECTOR_VOLUME],
        }),
        context,
        "apply-observability",
        feature="otlp-signal-journals-v1"
        if limits
        else "bundle-group-writable-directories",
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
        required = SERVICES if external_collector else SERVICES | {"host-collector"}
        if required <= running and healthy:
            # The scheduler performs external collector handoff only after
            # this ready result commits; do not publish from an in-flight job.
            return {
                "zoneId": zone_id,
                "site": site,
                "storage": "local",
                **({"signalLimitsMiB": limits} if limits else {}),
                "bundleVersion": BUNDLE_VERSION,
                **({"directMetricsPilot": bool(direct)} if policy is not None else {}),
                "receiptCopies": 2
                if peer and zone.ingestionMode == "two-receipt"
                else 1,
                "ingestionMode": zone.ingestionMode,
                "replication": "producer-queues-or-peer-outbox"
                if endpoints
                else "synchronous"
                if peer
                else "local",
            }
        attempt += 1
        time.sleep(3)
    raise DomainError("unavailable", "Observability stack did not become ready")
