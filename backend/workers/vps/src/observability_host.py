"""Install a standalone host collector through the existing agent."""

import hashlib
import ipaddress
import json
import os
import re
import stat
import time
from types import SimpleNamespace

import httpx
from sqlalchemy import cast, func, select

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.infrastructure.execution import checkpoint
from platform_backend.infrastructure.http import create_http_client
from platform_backend.modules.identity.repository import IdentityRepository
from platform_backend.modules.observability import recovery_staging
from platform_backend.modules.observability.metrics_gateway import (
    DIRECT_HEADER,
    producer_proof,
)
from platform_backend.modules.observability.otlp_gateway import (
    COLLECTION_FANOUT_HEADER,
    COLLECTION_FANOUT_VALUE,
    issue_host_token,
)
from platform_backend.modules.observability.repository import (
    HOST_BUNDLE_VERSION,
    INGEST_BUNDLE_VERSION,
    CollectorRepository,
    ZoneRepository,
    ingestion_port,
    metrics_sidecar_port,
)
from platform_backend.modules.observability.service import scoped_job
from platform_backend.modules.vps.repository import jobs
from platform_backend.modules.vps.service import active_host

from .observability_collector import (
    HOST_METRICS_INTERVAL,
    VOLUME,
    collector_policy,
    fanout,
    metrics_pilot,
    render_collector,
)
from .observability_profile import INTERVAL, PROFILE


def metrics_policy_name(record):
    zone, host = record["zone_id"], record["host_id"]
    if re.fullmatch("obs_[a-f0-9]{32}", zone) and re.fullmatch(
        "vps_[a-f0-9]{32}", host
    ):
        return f"observability-host-metrics-{zone}-{host}.json"
    return None


def read_metrics_policy(state_dir, record):
    name = metrics_policy_name(record)
    if name is None:
        return None
    try:
        directory = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
        finally:
            os.close(directory)
        with os.fdopen(fd, "rb") as stream:
            state = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(state.st_mode)
                or state.st_uid != os.geteuid()
                or state.st_nlink != 1
                or stat.S_IMODE(state.st_mode) not in (0o400, 0o600)
            ):
                raise ValueError
            data = stream.read(4097)
            if not 0 < len(data) <= 4096:
                raise ValueError
            return data
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise DomainError(
            "invalid_input", "Unreadable scoped host metrics policy"
        ) from None


def unique_policy_values(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError
    return values


def scoped_metrics_policy(record, value):
    if value is None:
        return None
    try:
        policy = json.loads(value, object_pairs_hook=unique_policy_values)
        if (
            not isinstance(policy, dict)
            or set(policy) != {"zoneId", "vpsId", "collectionIntervalSeconds", "direct"}
            or not re.fullmatch("obs_[a-f0-9]{32}", policy["zoneId"])
            or not re.fullmatch("vps_[a-f0-9]{32}", policy["vpsId"])
            or type(policy["collectionIntervalSeconds"]) is not int
            or not HOST_METRICS_INTERVAL <= policy["collectionIntervalSeconds"] <= 300
            or type(policy["direct"]) is not bool
        ):
            raise ValueError
    except (TypeError, ValueError, RecursionError):
        raise DomainError(
            "invalid_input", "Invalid scoped host metrics policy"
        ) from None
    if (policy["zoneId"], policy["vpsId"]) == (record["zone_id"], record["host_id"]):
        return policy
    raise DomainError(
        "invalid_input", "Scoped host metrics policy does not match the collector"
    )


def managed_metrics_pilot(store, record):
    """Keep opted-in queues and rate if a different worker claims the job."""
    if store.engine.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import JSONB

        zone = cast(jobs.c.input, JSONB)["zoneId"].astext
        marker = (
            func.jsonb_typeof(cast(jobs.c.result, JSONB)["directMetricsPilot"])
            == "boolean"
        )
    else:
        zone = func.json_extract(jobs.c.input, "$.zoneId")
        marker = func.json_type(jobs.c.result, "$.directMetricsPilot").in_(
            ("true", "false")
        )
    query = (
        select(jobs.c.id)
        .where(
            jobs.c.host_id == record["host_id"],
            jobs.c.kind == "observability.collector",
            jobs.c.status == "succeeded",
            zone == record["zone_id"],
            marker,
        )
        .limit(1)
    )
    with store.engine.connect() as connection:
        return connection.scalar(query) is not None


def scoped_sidecars(
    store, zone_id, host_id, sites, accepted, *, embedded_primary=False
):
    pair = sorted(sites, key=lambda row: row["site"] != "primary")
    if (
        [row["site"] for row in pair] != ["primary", "recovery"]
        or pair[0 if embedded_primary else 1]["host_id"] != host_id
        or any(row["zone_id"] != zone_id for row in pair)
        or len({row["host_id"] for row in pair}) != 2
    ):
        raise DomainError(
            "conflict",
            "Metrics pilot requires the exact embedded primary collector"
            if embedded_primary
            else "Metrics pilot requires the exact standalone recovery collector",
        )
    journal, direct = [], []
    for row in pair:
        try:
            address = ipaddress.IPv4Address(row["mesh_ip"])
        except ValueError:
            raise DomainError(
                "conflict", "Metrics pilot gateway address changed"
            ) from None
        host = store.host(row["host_id"])
        if (
            not address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_unspecified
            or address.is_multicast
            or not host
            or not 1 <= row["id"] < 11000
            or host["status"] != "ready"
            or host["mesh_ip"] != str(address)
        ):
            raise DomainError("conflict", "Metrics pilot gateway placement changed")
        journal.append(f"http://{address}:{ingestion_port(row['id'])}")
        direct.append(f"http://{address}:{metrics_sidecar_port(row['id'])}")
    if accepted != journal or len({row["mesh_ip"] for row in pair}) != 2:
        raise DomainError(
            "conflict",
            "Metrics pilot requires two applied available-site ingress endpoints",
        )
    return tuple(direct)


def verify_sidecar_writers(endpoints, key, host_id, check):
    signing_key = bytes.fromhex(key)
    headers = {
        "Authorization": "Bearer " + issue_host_token(signing_key, host_id),
        COLLECTION_FANOUT_HEADER: COLLECTION_FANOUT_VALUE,
        DIRECT_HEADER: producer_proof(signing_key, host_id),
        "Content-Type": "text/plain",
    }
    try:
        with create_http_client(timeout=3, connect_timeout=1) as client:
            for endpoint in endpoints:
                # The exact writer authenticates but rejects the content type
                # before calling Mimir. The negative control fails at auth.
                for proof, code in ((headers[DIRECT_HEADER], 415), ("0" * 64, 401)):
                    check()
                    with client.stream(
                        "POST",
                        endpoint + "/v1/metrics",
                        content=b"",
                        headers={**headers, DIRECT_HEADER: proof},
                    ) as response:
                        if response.status_code != code:
                            raise DomainError(
                                "unavailable",
                                "Scoped metrics writer could not be verified",
                            )
    except httpx.HTTPError:
        raise DomainError(
            "unavailable", "Scoped metrics writer could not be verified"
        ) from None


@scoped_job
def configure_host_collector(store, job):
    request = json.loads(job["input"])
    collectors = CollectorRepository(store)
    record = collectors.get(job["host_id"])
    if (
        not record
        or record["job_id"] != job["id"]
        or record["generation"] != request["generation"]
        or record["zone_id"] != request.get("zoneId")
    ):
        return {"superseded": True}
    with store.engine.begin() as connection:
        recovery_staging.lock_placement(connection)
        if recovery_staging.collector_paused(
            connection, record["zone_id"], job["host_id"]
        ):
            return recovery_staging.staged_operation(record["zone_id"])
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
    from platform_backend.modules.observability.host_relay_repository import (
        HostRelayRepository,
    )

    relayed = host["id"] in HostRelayRepository(store).active_hosts()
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
    key = zones.signing_key(record["zone_id"])
    policy = scoped_metrics_policy(record, read_metrics_policy(store.state_dir, record))
    if (
        policy is None
        and any(
            row["site"] == "recovery" and row["host_id"] == host["id"] for row in sites
        )
        and managed_metrics_pilot(store, record)
    ):
        raise DomainError(
            "conflict",
            "This worker does not have the previously adopted host metrics policy",
        )
    profile = collector_policy(store.state_dir, record["zone_id"], host["id"])
    if profile and policy and policy["collectionIntervalSeconds"] != INTERVAL:
        raise DomainError(
            "conflict", "Collector interval differs from the direct metrics policy"
        )
    collector, config = render_collector(
        key,
        host["id"],
        host["mesh_ip"],
        ingestion_port(endpoint["id"]),
        43190,
        collector_profile=profile,
    )
    if any(
        site["site"] == "recovery" and site["host_id"] == host["id"] for site in sites
    ):
        collector["mem_limit"] = "512m"
    settings = json.loads(config)
    if relayed:
        # Keep journald/Docker log cursors and durable queues. Only host counters
        # switch to the authenticated management channel after first acceptance.
        settings["receivers"].pop("hostmetrics", None)
        settings["service"]["pipelines"].pop("metrics", None)
    settings["exporters"]["otlphttp"]["endpoint"] = (
        f"http://{endpoint['mesh_ip']}:{ingestion_port(endpoint['id'])}"
    )
    endpoints = zones.fanout_endpoints(record["zone_id"])
    if endpoints:
        fanout(settings, endpoints, drain_metrics=relayed and bool(policy))
    direct_endpoints = ()
    if policy:
        targets = scoped_sidecars(
            store, record["zone_id"], host["id"], sites, endpoints
        )
        if policy["direct"]:
            direct_endpoints = targets

        def verify_scope():
            checkpoint()
            if (
                collectors.get(host["id"]) != record
                or scoped_metrics_policy(
                    record, read_metrics_policy(store.state_dir, record)
                )
                != policy
                or scoped_sidecars(
                    store,
                    record["zone_id"],
                    host["id"],
                    zones.deployment_records(record["zone_id"]),
                    zones.fanout_endpoints(record["zone_id"]),
                )
                != targets
            ):
                raise DomainError(
                    "conflict", "Scoped metrics collector placement changed"
                )

        if direct_endpoints:
            verify_sidecar_writers(direct_endpoints, key, host["id"], verify_scope)
        context.check = verify_scope
        metrics_pilot(
            settings,
            key,
            host["id"],
            policy["collectionIntervalSeconds"],
            direct_endpoints,
        )
    if profile:
        previous_check = context.check

        def check_profile():
            previous_check()
            if (
                collector_policy(store.state_dir, record["zone_id"], host["id"])
                != profile
            ):
                raise DomainError(
                    "conflict", "Collector profile changed before dispatch"
                )

        context.check = check_profile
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
    from platform_backend.modules.observability.site_migration_images import host_bundle
    payload = host_bundle(store, job, record['zone_id'], {
            "files": {
                "compose.json": json.dumps(bundle),
                "collector.json": json.dumps(settings),
            },
            "directories": [VOLUME],
            "groupWritableDirectories": [VOLUME],
        })
    if '_nativeGeneration' in payload:
        context.job['generation'] = payload.pop('_nativeGeneration')
    agents.call(
        node,
        "apply",
        payload,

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
            return {
                "enabled": True,
                "bundleVersion": HOST_BUNDLE_VERSION,
                "fanoutEnabled": bool(endpoints),
                "transport": "icmp" if relayed else "wireguard",
                **(
                    {
                        "collectorProfile": PROFILE,
                        "hostMetricsIntervalSeconds": INTERVAL if not relayed else None,
                    }
                    if profile
                    else {}
                ),
                **(
                    {
                        "directMetricsPilot": bool(direct_endpoints),
                        "hostMetricsIntervalSeconds": policy[
                            "collectionIntervalSeconds"
                        ]
                        if not relayed
                        else None,
                    }
                    if policy
                    else {}
                ),
            }
        attempt += 1
        time.sleep(3)
    raise DomainError("unavailable", "VPS collector did not become ready")
