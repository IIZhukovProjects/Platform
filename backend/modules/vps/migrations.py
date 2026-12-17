"""Plan and approve VPS migrations without implicit data deletion."""

import json
import time
import math
from copy import deepcopy

from sqlalchemy import insert, select, update

from platform_backend.common.errors import DomainError
from platform_backend.modules.delivery.planning import available
from platform_backend.modules.vps import migration_state as state
from platform_backend.modules.vps.access import require_host
from platform_backend.modules.vps.migration_inventory import digest, inventory
from platform_backend.modules.vps.repository import audit, hosts, jobs


def require_operator(actor):
    if not actor.admin:
        raise DomainError(
            "forbidden", "Only a platform administrator may migrate VPS workloads"
        )


def capacity_of(row):
    try:
        value = available(row, ())
        stamp = json.loads(row["observation"]).get("observedAt")
        if (
            type(stamp) not in (int, float)
            or not math.isfinite(stamp)
            or stamp > time.time() + 30
        ):
            raise ValueError("Invalid observation clock")
        if any(
            type(number) not in (int, float) or not math.isfinite(number) or number < 0
            for number in (value.cpu, value.memory, value.disk)
        ):
            raise ValueError("Invalid capacity observation")
        return value
    except (TypeError, KeyError, ValueError):
        raise DomainError(
            "conflict", "VPS requires a complete fresh capacity observation"
        ) from None


def host_proof(row):
    return digest(
        {key: row[key] for key in ("id", "mesh_ip", "status", "public", "credential")}
    )


def public_operation(value):
    result = {
        key: value[key]
        for key in (
            "id",
            "planId",
            "sourceVpsId",
            "targetVpsId",
            "pipeline",
            "status",
            "createdAt",
            "finishedAt",
            "error",
            "canDetach",
            "remainingSourceConsumers",
        )
        if key in value
    }
    result["steps"] = [
        {
            key: step[key]
            for key in ("id", "label", "status", "operationId", "message")
            if key in step
        }
        for step in value["steps"]
    ]
    return result


def zone_ids(items):
    result = set()
    for item in items:
        payload = item["payload"]
        zone = (
            payload.get("zoneId")
            or (payload.get("zone") or {}).get("id")
            or (payload.get("configuration") or {}).get("zoneId")
        )
        if zone:
            result.add(zone)
        result.update(zone_ids(payload.get("catalogReferences", [])))
    return result


def identity_proof(row):
    return digest({key: row[key] for key in ("id", "mesh_ip", "credential")})


def public_plan(value):
    result = {
        key: value[key]
        for key in (
            "id",
            "sourceVpsId",
            "targetVpsId",
            "pipeline",
            "expiresAt",
            "blockers",
            "canExecute",
        )
    }
    result["items"] = [
        {key: part[key] for key in ("id", "kind", "label", "method", "blockers")}
        for part in value["items"]
    ]
    result["retainedInfrastructure"] = value["retainedInfrastructure"]
    result["dataMode"] = "preserve"
    result["deleteSourceAutomatically"] = False
    return result


class Migrations:
    def __init__(self, store, providers, native_reader=None):
        self.store = store
        self.providers = providers
        from .migration_native import read_native

        self.native_reader = native_reader or read_native
        self.records = state.MigrationRecords(store.engine)

    def prepare(self, actor, source_id, target_id, pipeline):
        require_operator(actor)
        if pipeline not in ("workloads", "infrastructure"):
            raise DomainError("invalid_input", "Unknown VPS migration pipeline")
        if source_id == target_id:
            raise DomainError("invalid_input", "Choose a different destination VPS")
        source, target = (
            require_host(self.store, source_id),
            require_host(self.store, target_id),
        )
        if source["status"] != "ready":
            raise DomainError("conflict", "Source VPS must have a ready managed agent")
        capacity = capacity_of(target)
        native = self.native_reader(self.store, source)
        blockers = []
        source_arch = json.loads(source["observation"]).get("architecture")
        target_arch = json.loads(target["observation"]).get("architecture")
        if source_arch and target_arch and source_arch != target_arch:
            blockers.append("Source and destination architectures differ")
        with self.store.engine.connect() as connection:
            snapshot = inventory(self.store, source_id, connection)
            metadata_hash = digest(snapshot)
            from .migration_native import add_native
            from platform_backend.modules.delivery.repository import environments

            snapshot = add_native(
                snapshot,
                native,
                [
                    json.loads(raw)
                    for raw in connection.scalars(select(environments.c.payload))
                ],
            )
            if connection.execute(
                select(state.locks.c.host).where(
                    state.locks.c.host.in_((source_id, target_id)),
                )
            ).first():
                blockers.append(
                    "Source or destination already belongs to an unresolved migration"
                )
            if connection.execute(
                select(jobs.c.id)
                .where(
                    jobs.c.host_id.in_((source_id, target_id)),
                    jobs.c.status.in_(("queued", "running", "needs_attention")),
                    jobs.c.kind != "vps.observe",
                )
                .limit(1)
            ).first():
                blockers.append("Resolve active VPS operations before migration")
        if pipeline == "infrastructure" and snapshot["workloads"]:
            blockers.append(
                "Move all applications, data and ingress before infrastructure migration"
            )
        priority = {
            "backup-target": 0,
            "data": 1,
            "configuration": 2,
            "application": 3,
            "paused-application": 3,
            "paused-consumer": 4,
            "refresh": 4,
            "ingress": 5,
            "platform-installation": 0,
            "platform-configuration": 1,
            "observability-collector": 2,
            "observability-host-monitoring": 2,
            "observability": 3,
            "monitoring": 4,
        }
        items = sorted(
            deepcopy(snapshot[pipeline]),
            key=lambda item: (priority.get(item["kind"], 10), item["id"]),
        )
        retiring_zones = {
            part["payload"].get("zoneId")
            for part in items
            if part["kind"] == "observability-collector"
        }
        for part in items:
            if (
                part["kind"] == "observability"
                and part["payload"]["zone"]["id"] in retiring_zones
            ):
                part["payload"]["retireCollectorFirst"] = True
        for part in sorted(items, key=lambda value: value["kind"] != "observability"):
            if part["kind"] == "platform-installation":
                part["payload"]["deferredGrafanaPublications"] = [
                    publication
                    for zone in items
                    if zone["kind"] == "observability"
                    for publication in zone["payload"].get("publications", [])
                ]
                hub = self.store.network().get("hub_host")
                if hub:
                    part["payload"]["privateRelayHubId"] = hub["id"]
            part["blockers"].extend(
                self.providers.preflight(actor, part, source, target)
            )
        totals = {"cpu": 0.0, "memory": 0, "disk": 0}
        # Reserve for the complete environment, including replicas on other VPS.
        from platform_backend.modules.delivery.repository import environments

        with self.store.engine.connect() as connection:
            for part in items:
                if part["kind"] == "application":
                    raw = connection.scalar(
                        select(environments.c.payload).where(
                            environments.c.id == part["payload"]["environmentId"]
                        )
                    )
                    totals["cpu"] += 0.25
                    totals["memory"] += 128 * 1024**2
                    totals["disk"] += 128 * 1024**2
                    active = json.loads(raw)["active"]
                    for endpoint in active["instances"]:
                        request = endpoint.get("resources")
                        if request is None:
                            part["blockers"].append(
                                "Resource reservations must be reconciled before migration"
                            )
                            continue
                        totals["cpu"] += request["cpuCores"]
                        totals["memory"] += request["memoryMiB"] * 1024**2
                        totals["disk"] += request["diskMiB"] * 1024**2
                elif part["kind"] != "paused-consumer" and part["payload"].get(
                    "reservation"
                ):
                    quota = part["payload"]["reservation"]
                    for key in totals:
                        if (
                            type(quota.get(key)) not in (int, float)
                            or not math.isfinite(quota[key])
                            or quota[key] < 0
                        ):
                            raise DomainError(
                                "conflict",
                                "Migration provider returned invalid capacity proof",
                            )
                        totals[key] += quota[key]
                elif part["kind"] == "data":
                    node = part["payload"]["node"]
                    totals["cpu"] += node["cpu"]
                    totals["memory"] += node["memoryBytes"]
                    totals["disk"] += node["diskBytes"] * 2
        for key, free in (
            ("cpu", capacity.cpu),
            ("memory", capacity.memory),
            ("disk", capacity.disk),
        ):
            if totals[key] > free:
                blockers.append(
                    "Destination has insufficient "
                    + key
                    + " for the complete migration"
                )
        value = {
            "id": state.identifier("vmp"),
            "sourceVpsId": source_id,
            "targetVpsId": target_id,
            "pipeline": pipeline,
            "actorId": actor.user_id,
            "expiresAt": time.time() + 600,
            "sourceProof": host_proof(source),
            "targetProof": host_proof(target),
            "sourceIdentity": identity_proof(source),
            "targetIdentity": identity_proof(target),
            "inventoryHash": metadata_hash,
            "items": items,
            "blockers": blockers,
            "nativeHash": digest(native),
            "retainedInfrastructure": [
                part["id"] for part in snapshot["infrastructure"] + snapshot["excluded"]
            ],
            "canExecute": not blockers and not any(part["blockers"] for part in items),
            "reservation": totals,
        }
        return self.records.plan(value)

    def plan(self, actor, source, identity):
        require_operator(actor)
        value = self.records.get_plan(identity)
        if value["sourceVpsId"] != source:
            raise DomainError("not_found", "Migration plan not found on this VPS")
        return public_plan(value)

    def get(self, actor, source, identity):
        require_operator(actor)
        value = self.records.get(identity)
        if value["sourceVpsId"] != source:
            raise DomainError("not_found", "Migration not found on this VPS")
        return public_operation(value)

    def history(self, actor, source):
        require_operator(actor)
        with self.store.engine.connect() as connection:
            return [
                public_operation(json.loads(raw))
                for raw in connection.scalars(
                    select(state.operations.c.payload)
                    .where(state.operations.c.source == source)
                    .order_by(state.operations.c.created.desc())
                    .limit(5)
                )
            ]

    def start(self, actor, source, plan_id, key):
        require_operator(actor)
        plan = self.records.get_plan(plan_id)
        if plan["sourceVpsId"] != source or plan["actorId"] != actor.user_id:
            raise DomainError(
                "not_found", "Migration plan not found for this actor and VPS"
            )
        scope = digest([actor.user_id, source, key])
        with self.store.engine.connect() as connection:
            old = (
                connection.execute(
                    select(state.operations).where(
                        state.operations.c.idempotency == scope
                    )
                )
                .mappings()
                .first()
            )
            if old:
                value = json.loads(old["payload"])
                if value["planId"] != plan_id:
                    raise DomainError(
                        "conflict", "Idempotency key belongs to another migration plan"
                    )
                return public_operation(value)
        native = self.native_reader(self.store, require_host(self.store, source))
        with state.transaction(self.store.engine) as connection:
            if connection.dialect.name == "postgresql":
                for lock_id in (721413, 721411, 721450):
                    connection.exec_driver_sql(
                        "SELECT pg_advisory_xact_lock(" + str(lock_id) + ")"
                    )
            if plan["pipeline"] == "infrastructure":
                from platform_backend.modules.observability.recovery_staging import (
                    lock_placement,
                )

                lock_placement(connection, in_sqlite_write=True)
            old = (
                connection.execute(
                    select(state.operations).where(
                        state.operations.c.idempotency == scope
                    )
                )
                .mappings()
                .first()
            )
            if old:
                value = json.loads(old["payload"])
                if value["planId"] != plan_id:
                    raise DomainError(
                        "conflict", "Idempotency key belongs to another migration plan"
                    )
                return public_operation(value)
            if digest(native) != plan["nativeHash"]:
                raise DomainError(
                    "revision_mismatch",
                    "Native source inventory changed; create a new plan",
                )
            if not plan["canExecute"] or plan["expiresAt"] < time.time():
                raise DomainError("conflict", "Migration plan is blocked or expired")
            rows = {
                row["id"]: dict(row)
                for row in connection.execute(
                    select(hosts)
                    .where(hosts.c.id.in_((source, plan["targetVpsId"])))
                    .order_by(hosts.c.id)
                    .with_for_update()
                ).mappings()
            }
            if set(rows) != {source, plan["targetVpsId"]}:
                raise DomainError("conflict", "A planned VPS no longer exists")
            from .migration_authority import readonly_control_job

            for pending in connection.execute(
                select(jobs).where(
                    jobs.c.host_id.in_((source, plan["targetVpsId"])),
                    jobs.c.status.in_(("queued", "running", "needs_attention")),
                )
            ).mappings():
                if not readonly_control_job(
                    pending["kind"], json.loads(pending["input"])
                ):
                    raise DomainError(
                        "conflict",
                        "Resolve VPS control mutations before migration admission",
                    )
            if (
                host_proof(rows[source]) != plan["sourceProof"]
                or host_proof(rows[plan["targetVpsId"]]) != plan["targetProof"]
            ):
                raise DomainError(
                    "revision_mismatch", "VPS configuration changed; create a new plan"
                )
            fresh = capacity_of(rows[plan["targetVpsId"]])
            for resource, free in (
                ("cpu", fresh.cpu),
                ("memory", fresh.memory),
                ("disk", fresh.disk),
            ):
                if plan["reservation"][resource] > free:
                    raise DomainError(
                        "conflict",
                        "Destination capacity changed; create a new migration plan",
                    )
            from platform_backend.modules.delivery.repository import environments

            for raw in connection.scalars(select(environments.c.payload)):
                current = json.loads(raw)
                involved = set(
                    (current.get("configuration") or {}).get("hosts", [])
                ) | set(current.get("pendingReservations", {}))
                if current.get("operationId") and involved.intersection(rows):
                    raise DomainError(
                        "conflict",
                        "Resolve delivery operations on both planned VPS before migration",
                    )
            from platform_backend.modules.data.repository import infra_jobs
            from platform_backend.modules.data.infra_repository import nodes

            cluster_ids = list(
                connection.scalars(
                    select(nodes.c.cluster_id).where(nodes.c.vps_id.in_(rows))
                )
            )
            if (
                cluster_ids
                and connection.execute(
                    select(infra_jobs.c.id)
                    .where(
                        infra_jobs.c.cluster_id.in_(cluster_ids),
                        infra_jobs.c.status.in_(
                            ("queued", "running", "outcome-unknown")
                        ),
                    )
                    .limit(1)
                ).first()
            ):
                raise DomainError(
                    "conflict",
                    "Resolve data operations on both planned VPS before migration",
                )
            if (
                digest(inventory(self.store, source, connection))
                != plan["inventoryHash"]
            ):
                raise DomainError(
                    "revision_mismatch",
                    "Source inventory changed; create a new migration plan",
                )
            if connection.execute(
                select(state.locks).where(state.locks.c.host.in_(rows))
            ).first():
                raise DomainError("conflict", "A planned VPS is already migrating")
            identity = state.identifier("vm")
            value = {
                "id": identity,
                "planId": plan_id,
                "sourceVpsId": source,
                "targetVpsId": plan["targetVpsId"],
                "pipeline": plan["pipeline"],
                "status": "queued",
                "createdAt": time.time(),
                "canDetach": False,
                "steps": [
                    {"id": part["id"], "label": part["label"], "status": "queued"}
                    for part in plan["items"]
                ],
                "remainingSourceConsumers": plan["retainedInfrastructure"],
            }
            connection.execute(
                insert(state.operations).values(
                    id=identity,
                    source=source,
                    target=plan["targetVpsId"],
                    actor=actor.user_id,
                    session=actor.session_id,
                    idempotency=scope,
                    status="queued",
                    payload=json.dumps(value),
                    owner=None,
                    lease=0,
                    created=value["createdAt"],
                )
            )
            resource_ids = {
                "environment:" + part["payload"]["environmentId"]
                for part in plan["items"]
                if part["payload"].get("environmentId")
            }
            resource_ids.update(
                "cluster:" + part["payload"]["clusterId"]
                for part in plan["items"]
                if part["payload"].get("clusterId")
            )
            if plan["pipeline"] == "infrastructure":
                resource_ids.add("infrastructure")
                affected_zones = zone_ids(plan["items"])
                resource_ids.update("zone:" + zone for zone in affected_zones)
                for pending in connection.execute(
                    select(jobs).where(
                        jobs.c.kind.startswith("observability.", autoescape=True),
                        jobs.c.status.in_(("queued", "running", "needs_attention")),
                    )
                ).mappings():
                    request = json.loads(pending["input"])
                    if (
                        request.get("zoneId") in affected_zones
                        or pending["kind"] == "observability.dns"
                    ):
                        raise DomainError(
                            "conflict",
                            "Resolve observability jobs before reserving their zones",
                        )
            if (
                resource_ids
                and connection.execute(
                    select(state.resources).where(
                        state.resources.c.resource.in_(resource_ids)
                    )
                ).first()
            ):
                raise DomainError(
                    "conflict",
                    "A planned domain resource already belongs to a migration",
                )
            for resource in sorted(resource_ids):
                connection.execute(
                    insert(state.resources).values(
                        resource=resource, operation=identity
                    )
                )
            for host in sorted(rows):
                connection.execute(
                    insert(state.locks).values(host=host, operation=identity)
                )
            for host_id, host_row in rows.items():
                public = json.loads(host_row["public"])
                public.update(
                    migrationId=identity, revision=public.get("revision", 1) + 1
                )
                if host_id == source:
                    public["schedulingEnabled"] = False
                connection.execute(
                    update(hosts)
                    .where(hosts.c.id == host_id)
                    .values(public=json.dumps(public))
                )
            audit(
                self.store,
                source,
                "vps.migration.requested",
                operation_id=identity,
                details={
                    "targetVpsId": plan["targetVpsId"],
                    "pipeline": plan["pipeline"],
                    "actorUserId": actor.user_id,
                },
                connection=connection,
            )
            return public_operation(value)

    def retry(self, actor, source, identity):
        value = self.get(actor, source, identity)
        with state.transaction(self.store.engine) as connection:
            row, value = state.load(connection, state.operations, identity)
            if row["actor"] != actor.user_id:
                raise DomainError(
                    "forbidden", "Only the migration owner may resume this operation"
                )
            if row["status"] != "failed" or row["lease"] >= time.time():
                raise DomainError(
                    "conflict", "Only a failed idle migration may be retried"
                )
            value.update(
                status="queued",
                error=None,
                retryGeneration=value.get("retryGeneration", 0) + 1,
            )
            connection.execute(
                update(state.operations)
                .where(state.operations.c.id == identity)
                .values(
                    payload=json.dumps(value),
                    status="queued",
                    actor=actor.user_id,
                    session=actor.session_id,
                )
            )
            return public_operation(value)
