"""Serialized desired state and immutable per-node jobs, shared by API replicas."""

import json
import time
from contextlib import contextmanager
from uuid import uuid4

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata
from sqlalchemy import (
    Column,
    Float,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    delete,
    insert,
    select,
    update,
)

from .models import NodeDeployment, PoolSpec, ProxyPool

pools = Table(
    "traffic_pools",
    metadata,
    Column("id", String, primary_key=True),
    Column("revision", Integer, nullable=False),
    Column("payload", Text, nullable=False),
)
nodes = Table(
    "traffic_nodes",
    metadata,
    Column("host_id", String, primary_key=True),
    Column("pool_id", ForeignKey(pools.c.id), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("enabled", Integer, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("applied_revision", Integer),
    Column("observation", Text),
    Column("observation_job_id", String),
    Column("job_id", String, nullable=False),
)

certificates = Table(
    "traffic_certificates",
    metadata,
    Column("pool_id", ForeignKey(pools.c.id), primary_key=True),
    Column("hostname", String, primary_key=True),
    Column("credential", Text, nullable=False),
    Column("expires_at", Float, nullable=False),
)

certificate_runs = Table(
    "traffic_certificate_runs",
    metadata,
    Column("pool_id", ForeignKey(pools.c.id), primary_key=True),
    Column("job_id", String, nullable=False),
)

references = Table(
    "traffic_resource_references",
    metadata,
    Column("pool_id", ForeignKey(pools.c.id), primary_key=True),
    Column("kind", String, primary_key=True),
    Column("resource_id", String, primary_key=True),
)


def resource_referenced(connection, kind, identity):
    return (
        connection.execute(
            select(references.c.pool_id)
            .where(references.c.kind == kind, references.c.resource_id == identity)
            .limit(1)
        ).first()
        is not None
    )


class TrafficRepository:
    def __init__(self, store):
        self.store = store
        self.engine = store.engine

    @contextmanager
    def transaction(self):
        with self.engine.begin() as c:
            if self.engine.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                c.exec_driver_sql("SELECT pg_advisory_xact_lock(721411)")
                c.exec_driver_sql("SELECT pg_advisory_xact_lock(721450)")
            yield c

    def _one(self, c, identity):
        row = c.execute(select(pools).where(pools.c.id == identity)).mappings().first()
        if not row:
            raise DomainError("not_found", "Public proxy pool not found")
        return ProxyPool(
            id=row["id"],
            revision=row["revision"],
            spec=PoolSpec.model_validate_json(row["payload"]),
        )

    def one(self, identity):
        with self.engine.connect() as c:
            return self._one(c, identity)

    def all(self):
        with self.engine.connect() as c:
            return [
                ProxyPool(
                    id=r.id,
                    revision=r.revision,
                    spec=PoolSpec.model_validate_json(r.payload),
                )
                for r in c.execute(select(pools).order_by(pools.c.id))
            ]

    def save(self, spec, actor, identity=None, revision=None, validate=None):
        with self.transaction() as c:
            if validate:
                validate(spec)
            if identity:
                previous = self._one(c, identity)
                if previous.revision != revision:
                    raise DomainError(
                        "revision_mismatch", "Proxy configuration has changed"
                    )
                generation = revision + 1
            else:
                identity = "edge_" + uuid4().hex
                generation = 1
            hostnames = {r.hostname for r in spec.routes}
            if c.execute(
                select(references.c.pool_id)
                .where(
                    references.c.kind == "domains",
                    references.c.resource_id.in_(hostnames),
                    references.c.pool_id != identity,
                )
                .limit(1)
            ).first():
                raise DomainError(
                    "conflict", "Domain is still served by another public proxy pool"
                )
            for other in c.execute(
                select(pools).where(pools.c.id != identity)
            ).mappings():
                occupied = {
                    r.hostname
                    for r in PoolSpec.model_validate_json(other["payload"]).routes
                }
                if occupied & hostnames:
                    raise DomainError(
                        "conflict", "Domain already belongs to another proxy pool"
                    )
            for node in spec.nodes:
                assignment = c.execute(
                    select(nodes.c.pool_id).where(nodes.c.host_id == node.vpsId)
                ).scalar_one_or_none()
                if assignment and assignment != identity:
                    raise DomainError(
                        "conflict", "VPS already belongs to another public proxy pool"
                    )
            values = {"revision": generation, "payload": spec.model_dump_json()}
            if generation == 1:
                c.execute(insert(pools).values(id=identity, **values))
            else:
                c.execute(update(pools).where(pools.c.id == identity).values(**values))
            self._add_references(c, identity, spec)
            desired = {node.vpsId for node in spec.nodes}
            previous_hosts = set(
                c.execute(
                    select(nodes.c.host_id).where(nodes.c.pool_id == identity)
                ).scalars()
            )
            for host_id in sorted(desired | previous_hosts):
                previous_node = (
                    c.execute(select(nodes).where(nodes.c.host_id == host_id))
                    .mappings()
                    .first()
                )
                task_generation = (
                    previous_node["generation"] + 1 if previous_node else 1
                )
                job = self.store.enqueue(
                    host_id,
                    "traffic.apply",
                    {
                        "poolId": identity,
                        "revision": generation,
                        "generation": task_generation,
                        "enabled": host_id in desired,
                        "requestedBy": actor.user_id,
                    },
                    f"{identity}:{generation}",
                    connection=c,
                )
                record = {
                    "pool_id": identity,
                    "revision": generation,
                    "generation": task_generation,
                    "enabled": int(host_id in desired),
                    "job_id": job["id"],
                }
                if host_id in previous_hosts:
                    c.execute(
                        update(nodes).where(nodes.c.host_id == host_id).values(**record)
                    )
                else:
                    c.execute(insert(nodes).values(host_id=host_id, **record))
            return ProxyPool(id=identity, revision=generation, spec=spec)

    def retry(self, identity, actor):
        with self.transaction() as c:
            self._one(c, identity)
            for row in (
                c.execute(select(nodes).where(nodes.c.pool_id == identity))
                .mappings()
                .all()
            ):
                job = self.store.enqueue(
                    row["host_id"],
                    "traffic.apply",
                    {
                        "poolId": identity,
                        "revision": row["revision"],
                        "generation": row["generation"] + 1,
                        "enabled": bool(row["enabled"]),
                        "requestedBy": actor.user_id,
                    },
                    uuid4().hex,
                    connection=c,
                )
                c.execute(
                    update(nodes)
                    .where(nodes.c.host_id == row["host_id"])
                    .values(job_id=job["id"], generation=row["generation"] + 1)
                )

    def assignment(self, host_id):
        with self.engine.connect() as c:
            row = (
                c.execute(select(nodes).where(nodes.c.host_id == host_id))
                .mappings()
                .first()
            )
            return dict(row) if row else None

    def deployments(self, identity):
        with self.engine.connect() as c:
            self._one(c, identity)
            records = (
                c.execute(select(nodes).where(nodes.c.pool_id == identity))
                .mappings()
                .all()
            )
        result = []
        for r in records:
            job = self.store.get_job(r["job_id"])
            outcome = json.loads(job["result"]) if job else {}
            observed = json.loads(r["observation"]) if r["observation"] else {}
            result.append(
                NodeDeployment(
                    runtimeStatus=(
                        "stale"
                        if observed and observed.get("checkedAt", 0) < time.time() - 180
                        else observed.get("state", "unknown")
                    ),
                    checkedAt=observed.get("checkedAt"),
                    runtimeError=observed.get("errorCode"),
                    vpsId=r["host_id"],
                    desiredRevision=r["revision"],
                    appliedRevision=r["applied_revision"],
                    enabled=bool(r["enabled"]),
                    operationId=r["job_id"],
                    status=job["status"] if job else "needs_attention",
                    error=job["error"] if job else "MISSING_OPERATION",
                    certificates=outcome.get("certificates", []),
                )
            )
        return result

    def _add_references(self, c, identity, spec):
        for backend in spec.backends:
            for kind, value in (
                ("projects", backend.projectId),
                ("applications", backend.applicationId),
                ("environments", backend.environmentId),
                ("services", backend.serviceId),
                *[("vps", replica.vpsId) for replica in backend.replicas],
            ):
                if not resource_referenced_by_pool(c, identity, kind, value):
                    c.execute(
                        insert(references).values(
                            pool_id=identity, kind=kind, resource_id=value
                        )
                    )

        for route in spec.routes:
            if not resource_referenced_by_pool(c, identity, "domains", route.hostname):
                c.execute(
                    insert(references).values(
                        pool_id=identity, kind="domains", resource_id=route.hostname
                    )
                )

    def acknowledge(self, host_id, job_id, revision):
        with self.transaction() as c:
            assignment = (
                c.execute(
                    select(nodes).where(
                        nodes.c.host_id == host_id, nodes.c.job_id == job_id
                    )
                )
                .mappings()
                .first()
            )
            if not assignment:
                return
            c.execute(
                update(nodes)
                .where(nodes.c.host_id == host_id, nodes.c.job_id == job_id)
                .values(applied_revision=revision)
            )
            pool = self._one(c, assignment["pool_id"])
            behind = c.execute(
                select(nodes.c.host_id).where(
                    nodes.c.pool_id == pool.id,
                    (nodes.c.applied_revision.is_(None))
                    | (nodes.c.applied_revision != pool.revision),
                )
            ).first()
            if not behind:
                c.execute(delete(references).where(references.c.pool_id == pool.id))
                self._add_references(c, pool.id, pool.spec)

    def record_observation(self, host_id, pool_id, value):
        with self.transaction() as c:
            c.execute(
                update(nodes)
                .where(nodes.c.host_id == host_id, nodes.c.pool_id == pool_id)
                .values(observation=json.dumps(value))
            )

    def schedule_observations(self):
        from platform_backend.modules.vps.repository import jobs

        with self.transaction() as c:
            for record in (
                c.execute(select(nodes).where(nodes.c.enabled == 1)).mappings().all()
            ):
                observed = (
                    json.loads(record["observation"]) if record["observation"] else {}
                )
                if observed.get("checkedAt", 0) > time.time() - 60:
                    continue
                previous = c.execute(
                    select(jobs.c.status).where(
                        jobs.c.id == record["observation_job_id"]
                    )
                ).scalar_one_or_none()
                if previous in ("queued", "running"):
                    continue
                job = self.store.enqueue(
                    record["host_id"],
                    "traffic.observe",
                    {"poolId": record["pool_id"], "requestedBy": "service:control"},
                    str(int(time.time() // 60)) + ":" + record["pool_id"],
                    connection=c,
                )
                c.execute(
                    update(nodes)
                    .where(nodes.c.host_id == record["host_id"])
                    .values(observation_job_id=job["id"])
                )

    def certificate_operation(self, identity):
        with self.engine.connect() as c:
            job_id = c.execute(
                select(certificate_runs.c.job_id).where(
                    certificate_runs.c.pool_id == identity
                )
            ).scalar_one_or_none()
        return self.store.get_job(job_id) if job_id else None

    def enqueue_certificates(self, identity, actor, *, scheduled=False):
        with self.transaction() as c:
            pool = self._one(c, identity)
            if not pool.spec.nodes:
                raise DomainError("conflict", "Proxy pool is being deleted")
            old_id = c.execute(
                select(certificate_runs.c.job_id).where(
                    certificate_runs.c.pool_id == identity
                )
            ).scalar_one_or_none()
            from platform_backend.modules.vps.repository import jobs

            old = (
                c.execute(select(jobs).where(jobs.c.id == old_id)).mappings().first()
                if old_id
                else None
            )
            if old and (
                old["status"] in ("queued", "running")
                or (scheduled and old["created_at"] > time.time() - 3600)
            ):
                return dict(old)
            job = self.store.enqueue(
                pool.spec.nodes[0].vpsId,
                "traffic.certificates",
                {
                    "poolId": identity,
                    "revision": pool.revision,
                    "requestedBy": actor.user_id,
                },
                uuid4().hex,
                connection=c,
            )
            if old_id:
                c.execute(
                    update(certificate_runs)
                    .where(certificate_runs.c.pool_id == identity)
                    .values(job_id=job["id"])
                )
            else:
                c.execute(
                    insert(certificate_runs).values(pool_id=identity, job_id=job["id"])
                )
            return job

    def certificate_records(self, identity):
        with self.engine.connect() as c:
            return [
                dict(row)
                for row in c.execute(
                    select(certificates).where(certificates.c.pool_id == identity)
                ).mappings()
            ]

    def save_certificate(self, identity, hostname, credential, expires_at):
        with self.transaction() as c:
            pool = self._one(c, identity)
            if hostname not in {
                r.hostname for r in pool.spec.routes if r.tls == "automatic"
            }:
                raise DomainError(
                    "conflict", "Domain is no longer part of this proxy pool"
                )
            where = (
                certificates.c.pool_id == identity,
                certificates.c.hostname == hostname,
            )
            values = {
                "credential": self.store.encrypt(credential),
                "expires_at": expires_at,
            }
            if c.execute(select(certificates.c.hostname).where(*where)).first():
                c.execute(update(certificates).where(*where).values(**values))
            else:
                c.execute(
                    insert(certificates).values(
                        pool_id=identity, hostname=hostname, **values
                    )
                )

    def release(self, host_id, job_id):
        with self.transaction() as c:
            assignment = (
                c.execute(
                    select(nodes).where(
                        nodes.c.host_id == host_id,
                        nodes.c.job_id == job_id,
                        nodes.c.enabled == 0,
                    )
                )
                .mappings()
                .first()
            )
            if not assignment:
                return
            pool_id = assignment["pool_id"]
            c.execute(
                delete(nodes).where(
                    nodes.c.host_id == host_id,
                    nodes.c.job_id == job_id,
                    nodes.c.enabled == 0,
                )
            )
            pool = self._one(c, pool_id)
            if (
                not pool.spec.nodes
                and not c.execute(
                    select(nodes.c.host_id).where(nodes.c.pool_id == pool_id)
                ).first()
            ):
                c.execute(delete(references).where(references.c.pool_id == pool_id))
                c.execute(delete(certificates).where(certificates.c.pool_id == pool_id))
                c.execute(
                    delete(certificate_runs).where(
                        certificate_runs.c.pool_id == pool_id
                    )
                )
                c.execute(delete(pools).where(pools.c.id == pool_id))


def resource_referenced_by_pool(connection, identity, kind, value):
    return (
        connection.execute(
            select(references.c.pool_id).where(
                references.c.pool_id == identity,
                references.c.kind == kind,
                references.c.resource_id == value,
            )
        ).first()
        is not None
    )


def vps_public_consumers(engine, host_id):
    with engine.connect() as c:
        reserved = (
            c.execute(select(nodes.c.pool_id).where(nodes.c.host_id == host_id))
            .scalars()
            .all()
        )
        replicas = (
            c.execute(
                select(references.c.pool_id).where(
                    references.c.kind == "vps", references.c.resource_id == host_id
                )
            )
            .scalars()
            .all()
        )
        return sorted(set(reserved) | set(replicas))
