"""Delivery records and leased operations shared by API and worker replicas."""

import json
import logging
import time
from contextlib import contextmanager
from uuid import uuid4

from platform_backend.infrastructure.trace_jobs import remember
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.migration_authority import require_environment_authority
from platform_backend.infrastructure.database import metadata
from platform_backend.infrastructure.execution import LeaseLost
from sqlalchemy import (
    BigInteger,
    Column,
    Float,
    Index,
    String,
    Table,
    Text,
    insert,
    literal,
    select,
    or_,
    func,
    cast,
    update,
)


def table(name, *columns):
    return Table(
        "delivery_" + name,
        metadata,
        Column("id", String, primary_key=True),
        Column("payload", Text, nullable=False),
        *columns,
    )


snapshots = table(
    "snapshots", Column("application", String, nullable=False, index=True)
)
releases = table("releases", Column("application", String, nullable=False, index=True))
plans = table("plans", Column("application", String, nullable=False, index=True))
environments = table("environments")
credentials = table("credentials")
jobs = table(
    "jobs",
    Column("application", String, nullable=False, index=True),
    Column("environment", String),
    Column("status", String, nullable=False),
    Column("created", Float, nullable=False),
    Column("lease", Float),
    Column("owner", String),
    Column("idem", String, unique=True),
)
Index("ix_delivery_jobs_pending", jobs.c.status, jobs.c.created)
TABLES = [snapshots, releases, plans, environments, credentials, jobs]


def identifier(prefix):
    return prefix + "_" + uuid4().hex


class Records:
    def __init__(self, connection):
        self.connection = connection

    def one(self, table, identity, *, required=True):
        value = self.connection.scalar(
            select(table.c.payload).where(table.c.id == identity)
        )
        if value is None and required:
            raise DomainError("not_found", "Delivery record not found")
        return json.loads(value) if value is not None else None

    def list(self, table, application, limit=100):
        ordering = jobs.c.created.desc() if table is jobs else table.c.id
        query = (
            select(table.c.payload)
            .where(table.c.application == application)
            .order_by(ordering)
        )
        return [json.loads(v) for v in self.connection.scalars(query.limit(limit))]

    def latest_cache_release(self, application) -> tuple[int, dict | None]:
        if self.connection.dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import JSONB

            payload = cast(jobs.c.payload, JSONB)
            cache_generation = payload["cacheGeneration"].astext
            finished_at = payload["finishedAt"].astext
        else:
            cache_generation = func.json_extract(jobs.c.payload, "$.cacheGeneration")
            finished_at = func.json_extract(jobs.c.payload, "$.finishedAt")
        generation = func.coalesce(cast(cache_generation, BigInteger), 0)
        # Select one release ID before projecting its potentially large manifest.
        latest = (
            select(releases.c.id, generation.label("generation"))
            .select_from(jobs.join(releases, releases.c.id == literal("release_") + jobs.c.id))
            .where(
                jobs.c.application == application,
                releases.c.application == application,
                jobs.c.status == "succeeded",
                jobs.c.environment.is_(None),
            )
            .order_by(generation.desc(), cast(finished_at, Float).desc().nulls_last(), jobs.c.id.desc())
            .limit(1)
            .subquery()
        )
        row = self.connection.execute(
            select(latest.c.generation, releases.c.payload)
            .select_from(latest.join(releases, releases.c.id == latest.c.id))
        ).first()
        return (int(row.generation), json.loads(row.payload)) if row else (0, None)

    def add(self, table, identity, value, **columns):
        self.connection.execute(
            insert(table).values(id=identity, payload=json.dumps(value), **columns)
        )

        if table is jobs:
            remember(self.connection, identity)

    def save(self, table, identity, value, **columns):
        result = self.connection.execute(
            update(table)
            .where(table.c.id == identity)
            .values(payload=json.dumps(value), **columns)
        )
        if result.rowcount != 1:
            raise DomainError("not_found", "Delivery record not found")

        if (table is jobs and columns.get("status") in ("succeeded", "failed", "needs_attention")
                and value.get("kind") in ("deploy", "rollback")):
            # Also covers terminal transitions recovered from an expired lease.
            try:
                from platform_backend.modules.observability.personal_notifications import release_finished
                with self.connection.begin_nested():
                    release_finished(self.connection, value)
            except Exception as exc:
                logging.getLogger(__name__).warning("Release notification unavailable: %s", type(exc).__name__)

    def environment(self, identity):
        return self.one(environments, identity, required=False) or {
            "id": identity,
            "revision": 0,
            "configurationRevision": 0,
            "configuration": None,
            "active": None,
            "operationId": None,
            "needsAttention": False,
        }

    def all_environments(self):
        return [
            json.loads(value)
            for value in self.connection.scalars(select(environments.c.payload))
        ]

    def save_environment(self, state):
        require_environment_authority(self.connection, state)
        ident = state["id"]
        if self.one(environments, ident, required=False) is None:
            self.add(environments, ident, state)
        else:
            self.save(environments, ident, state)

    def by_key(self, key):
        value = self.connection.scalar(select(jobs.c.payload).where(jobs.c.idem == key))
        return json.loads(value) if value else None

    def queue(self, application, actor, kind, payload, key, environment=None):
        value = {
            "id": identifier(kind),
            "applicationId": application,
            "environmentId": environment,
            "actorId": actor,
            "kind": kind,
            "status": "queued",
            "request": payload,
            "createdAt": time.time(),
            "steps": [],
            "result": None,
            "error": None,
        }
        self.add(
            jobs,
            value["id"],
            value,
            application=application,
            environment=environment,
            status="queued",
            created=value["createdAt"],
            idem=key,
        )
        return value


class DeliveryRepository:
    def __init__(self, engine):
        self.engine = engine

    def overview(self, application_ids, environment_ids):
        if not application_ids:
            return dict(states={}, operations=[], releases=[])
        with self.engine.connect() as c:
            states = {v['id']: v for raw in c.scalars(select(environments.c.payload)
                      .where(environments.c.id.in_(environment_ids))) for v in [json.loads(raw)]}
            operation_ids = [s['operationId'] for s in states.values() if s.get('operationId')]
            ranked = select(jobs.c.id, func.row_number().over(
                partition_by=(jobs.c.application, jobs.c.environment),
                order_by=(jobs.c.created.desc(), jobs.c.id.desc())).label('rank')).where(
                    jobs.c.application.in_(application_ids)).subquery()
            operations = [json.loads(v) for v in c.scalars(select(jobs.c.payload).where(
                jobs.c.application.in_(application_ids), or_(
                    jobs.c.status.in_(['queued', 'running']), jobs.c.id.in_(operation_ids),
                    jobs.c.id.in_(select(ranked.c.id).where(ranked.c.rank == 1)))))]
            release_ids = {s['active']['releaseId'] for s in states.values() if s.get('active')}
            if c.dialect.name == 'postgresql':
                from sqlalchemy.dialects.postgresql import JSONB
                sha = cast(releases.c.payload, JSONB)['commitSha'].astext
            else:
                sha = func.json_extract(releases.c.payload, '$.commitSha')
            versions = [dict(id=identity, commitSha=commit) for identity, commit in c.execute(
                select(releases.c.id, sha).where(releases.c.id.in_(release_ids),
                                                releases.c.application.in_(application_ids)))]
        return dict(states=states, operations=operations, releases=versions)

    def gateway_endpoints(self):
        with self.transaction() as records:
            return {
                state["id"].replace("_", "-") + ".apps.platform.internal": {
                    "port": state["active"]["gateway"]["port"],
                    "components": sorted({ep["component"] for ep in state["active"]["instances"]}),
                }
                for state in records.all_environments() if state["active"]
            }

    def gateway_bindings(self, deployment, kind="internalGateways"):
        with self.transaction() as records:
            operation = records.one(jobs, deployment, required=False)
            return (operation or {}).get("dependencies", {}).get(kind)

    @contextmanager
    def transaction(self, write=False):
        with self.engine.begin() as connection:
            if write:
                if connection.dialect.name == "sqlite":
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                else:
                    connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721413)")
            from platform_backend.infrastructure.execution import checkpoint
            checkpoint(connection)
            yield Records(connection)

    def claim(self, owner, kinds=None):
        with self.transaction(write=True) as records:
            now = time.time()
            stale = records.connection.scalars(
                select(jobs.c.id).where(
                    jobs.c.status == "running",
                    jobs.c.lease < now,
                )
            ).all()
            for ident in stale:
                expired = records.connection.execute(
                    update(jobs)
                    .where(jobs.c.id == ident, jobs.c.lease < now)
                    .values(lease=None)
                )
                if expired.rowcount != 1:
                    continue
                operation = records.one(jobs, ident)
                if operation["kind"] == "reconcile":
                    operation.update(status="failed", finishedAt=now,
                                     error="Reconciliation lease expired; a fresh observation is required")
                    state = records.environment(operation["environmentId"])
                    if state["operationId"] == ident:
                        state["operationId"] = None
                        state["reconcileRetryAfter"] = now + 30
                        records.save_environment(state)
                elif operation["kind"] == "build":
                    operation.update(status="queued", steps=[], startedAt=None)
                else:
                    operation.update(
                        status="needs_attention",
                        finishedAt=now,
                        error="Worker lease expired; inspect saved steps and agent state",
                    )
                    state = records.environment(operation["environmentId"])
                    state["needsAttention"] = True
                    completed = state.get("lifecycleCompletion") or {}
                    if operation["kind"] in {"suspend", "resume"} and completed.get("operationId") == ident:
                        operation.update(status="succeeded", error=None, result=completed["result"])
                        state.update(operationId=None, needsAttention=False, pendingReservations={})
                    elif state["active"] and state["active"]["deploymentId"] == ident:
                        operation.update(
                            status="succeeded", error=None, result=state["active"]
                        )
                        state.update(
                            operationId=None,
                            needsAttention=False,
                            pendingReservations={},
                        )
                    records.save_environment(state)
                records.save(
                    jobs,
                    ident,
                    operation,
                    status=operation["status"],
                    owner=None,
                    lease=None,
                )
            pending = select(jobs.c.id).where(jobs.c.status == "queued")
            if kinds == {"build"}:
                pending = pending.where(jobs.c.environment.is_(None))
            elif kinds and "build" not in kinds:
                pending = pending.where(jobs.c.environment.is_not(None))
            elif kinds == set():
                return None
            ident = records.connection.scalar(
                pending.order_by(jobs.c.created, jobs.c.id).limit(1)
            )
            if ident is None:
                return None
            operation = records.one(jobs, ident)
            operation.update(status="running", startedAt=now)
            records.save(
                jobs, ident, operation, status="running", owner=owner, lease=now + 180
            )
            return operation

    def check(self, records, ident, owner):
        row = records.connection.execute(
            select(jobs.c.owner, jobs.c.lease, jobs.c.status).where(jobs.c.id == ident)
        ).one()
        if row.owner != owner or row.status != "running" or row.lease <= time.time():
            raise LeaseLost("Delivery lease lost")

    def renew(self, ident, owner):
        with self.engine.begin() as connection:
            now = time.time()
            renewed = connection.execute(
                update(jobs)
                .where(
                    jobs.c.id == ident,
                    jobs.c.owner == owner,
                    jobs.c.status == "running",
                    jobs.c.lease > now,
                )
                .values(lease=now + 180)
            )
            if renewed.rowcount != 1:
                raise LeaseLost("Delivery lease lost")


def vps_consumers(engine, identity):
    with engine.connect() as connection:
        for value in connection.scalars(select(environments.c.payload)):
            state = json.loads(value)
            active = state["active"] or (state.get("suspended") or {}).get("active")
            if active and (
                active["gateway"]["vpsId"] == identity
                or any(
                    instance["vpsId"] == identity for instance in active["instances"]
                )
            ):
                return True
            if state["operationId"] and (
                identity in (state["configuration"] or {}).get("hosts", [])
                or identity in state.get("pendingReservations", {})
            ):
                return True
    return False


def catalog_in_use(connection, kind, identity):
    for payload in connection.scalars(select(environments.c.payload)):
        state = json.loads(payload)
        if not (state["active"] or state["operationId"] or state.get("suspended")):
            continue
        if kind == "environments" and state["id"] == identity:
            return True
        active = state["active"] or (state.get("suspended") or {}).get("active")
        if (
            kind == "services"
            and active
            and any(i["serviceId"] == identity for i in active["instances"])
        ):
            return True
    return False
