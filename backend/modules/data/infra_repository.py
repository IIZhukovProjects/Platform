"""Data infrastructure metadata and leases; encrypted requests stay private."""

from contextlib import contextmanager
import json
import hashlib
import time
from sqlalchemy import (
    Table,
    Column,
    String,
    Text,
    ForeignKey,
    select,
    insert,
    update,
    delete,
)
from platform_backend.infrastructure.trace_jobs import remember
from platform_backend.infrastructure.database import metadata, authority_read_scope, authority_advisory_lock
from platform_backend.common.errors import DomainError
from .repository import DataRepository, Records as DataRecords, infra_jobs, now
from .models import (
    NodeAssignment,
    DeploymentPlan,
    InfrastructureJob,
    BackupTarget,
    BackupPolicy,
    BackupArtifact,
    ResourceGrant,
)


def table(name, *columns):
    return Table(
        name,
        metadata,
        Column("id", String, primary_key=True),
        Column("payload", Text, nullable=False),
        *columns,
    )


plans = table(
    "data_deployment_plans",
    Column("cluster_id", ForeignKey("data_clusters.id"), nullable=False),
)
nodes = table(
    "data_nodes",
    Column("cluster_id", ForeignKey("data_clusters.id"), nullable=False),
    Column("vps_id", ForeignKey("control_hosts.id"), nullable=False),
)
targets = table(
    "data_backup_targets",
    Column("vps_id", ForeignKey("control_hosts.id"), nullable=True),
    Column("resource_id", ForeignKey("data_resources.id"), nullable=True),
)
policies = table(
    "data_backup_policies",
    Column("cluster_id", ForeignKey("data_clusters.id"), nullable=False, unique=True),
)
backups = table(
    "data_backup_artifacts",
    Column("cluster_id", ForeignKey("data_clusters.id"), nullable=False),
)
grants = table(
    "data_resource_grants",
    Column("resource_id", ForeignKey("data_resources.id"), nullable=False),
)
TABLES = [plans, nodes, targets, policies, backups, grants]
ENTITIES = {
    "plans": (plans, DeploymentPlan),
    "nodes": (nodes, NodeAssignment),
    "targets": (targets, BackupTarget),
    "policies": (policies, BackupPolicy),
    "backups": (backups, BackupArtifact),
    "grants": (grants, ResourceGrant),
}


def public_job(data):
    return InfrastructureJob.model_validate(
        {k: v for k, v in data.items() if k in InfrastructureJob.model_fields}
    )


def _job_authority(connection, identifier, *, write=False):
    """Freeze one queue record without excluding unrelated catalog readers.

    Shared catalog scopes can check a lease while queue-only writes run. The
    exact job stays frozen until that check ends. A distinct bigint namespace
    avoids the small global authority keys; hash collisions only serialize work.
    Catalog writers retain their existing outer exclusive barrier.
    """
    key = (1 << 62) | (int.from_bytes(
        hashlib.sha256(('data-infra-job:'+identifier).encode()).digest()[:8], 'big') & ((1 << 62)-1))
    with authority_read_scope(connection, not write):
        authority_advisory_lock(connection, key)


class InfrastructureRecords:
    def __init__(self, records):
        self.catalog = records
        self.connection = records.connection

    def all(self, kind, *, cluster_id=None, vps_id=None):
        table, model = ENTITIES[kind]
        query = select(table.c.payload)
        if cluster_id is not None:
            query = query.where(table.c.cluster_id == cluster_id)
        if vps_id is not None:
            query = query.where(table.c.vps_id == vps_id)
        return [model.model_validate_json(p) for p in self.connection.scalars(query)]

    def one(self, kind, id):
        table, model = ENTITIES[kind]
        p = self.connection.execute(
            select(table.c.payload).where(table.c.id == id)
        ).scalar_one_or_none()
        if p is None:
            raise DomainError("not_found", "Infrastructure resource not found")
        return model.model_validate_json(p)

    def save(self, kind, model, new=False):
        table, _ = ENTITIES[kind]
        values = {"payload": model.model_dump_json()}
        for column, field in (
            ("cluster_id", "clusterId"),
            ("vps_id", "vpsId"),
            ("resource_id", "resourceId"),
        ):
            if column in table.c:
                values[column] = getattr(model, field)
        stmt = (
            insert(table).values(id=model.id)
            if new
            else update(table).where(table.c.id == model.id)
        )
        self.connection.execute(stmt.values(**values))
        return model

    def remove(self, kind, id):
        self.connection.execute(
            delete(ENTITIES[kind][0]).where(ENTITIES[kind][0].c.id == id)
        )

    def jobs(self, statuses=None, cluster_id=None):
        query = select(infra_jobs.c.payload)
        if statuses:
            query = query.where(infra_jobs.c.status.in_(statuses))
        if cluster_id:
            query = query.where(infra_jobs.c.cluster_id == cluster_id)
        return [json.loads(p) for p in self.connection.execute(query).scalars()]

    def by_key(self, key):
        payload = self.connection.execute(
            select(infra_jobs.c.payload)
            .where(infra_jobs.c.payload.contains('"idem": "' + key + '"'))
            .limit(1)
        ).scalar_one_or_none()
        return json.loads(payload) if payload else None

    def job(self, id):
        _job_authority(self.connection, id)
        p = self.connection.execute(
            select(infra_jobs.c.payload).where(infra_jobs.c.id == id)
        ).scalar_one_or_none()
        if p is None:
            raise DomainError("not_found", "Infrastructure job not found")
        return json.loads(p)

    def save_job(self, data, new=False):
        _job_authority(self.connection, data["id"], write=True)
        values = {"payload": json.dumps(data), "status": data["status"]}
        stmt = (
            insert(infra_jobs).values(id=data["id"], cluster_id=data["clusterId"])
            if new
            else update(infra_jobs).where(infra_jobs.c.id == data["id"])
        )
        self.connection.execute(stmt.values(**values))
        if new:
            remember(self.connection, data["id"])


class InfrastructureRepository:
    def __init__(self, engine):
        self.catalog = DataRepository(engine)
        self.engine = engine

    @contextmanager
    def transaction(self):
        with self.catalog.transaction() as records:
            yield InfrastructureRecords(records)

    @contextmanager
    def read_transaction(self):
        """Public metadata GETs do not join the exclusive catalog writer queue.

        Workers and private reveals retain their authoritative/fenced scopes.
        """
        with self.catalog.read_transaction() as records:
            yield InfrastructureRecords(records)

    @contextmanager
    def authorization_transaction(self):
        """Metadata-only worker preflight; catalog writers still exclude it.

        Do not use for job/catalog updates, private reveals or native I/O.
        PostgreSQL also rejects accidental DML in this transaction.
        """
        with self.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            elif connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            with authority_read_scope(connection, True):
                authority_advisory_lock(connection, 721411)
                yield InfrastructureRecords(DataRecords(connection))

    def schedule_pending(self):
        """Negative-only hint; close before the authoritative writer recheck.

        An idle scheduler neither changes catalog availability nor issues work.
        A concurrent new policy/observation can wait until the next tick. A
        positive hint must still run the original complete locked scheduler.
        """
        stamp = now()
        with self.engine.connect() as connection:
            records = InfrastructureRecords(DataRecords(connection))
            if any(policy.enabled and policy.nextRunAt <= stamp
                   for policy in records.all("policies")):
                return True
            blocked = {job["clusterId"] for job in records.jobs(
                statuses=("queued", "running", "outcome-unknown"))}
            connected = None
            for cluster in records.catalog.all("clusters"):
                if (cluster.phase not in ("ready", "degraded", "registered")
                        or cluster.id in blocked
                        or cluster.lastObservedAt is not None
                        and (stamp - cluster.lastObservedAt).total_seconds() < 30):
                    continue
                if cluster.management == "external":
                    if connected is None:
                        connected = {c.clusterId for c in records.catalog.all("connections")}
                    if cluster.id not in connected:
                        continue
                return True
        return False

    @contextmanager
    def _lease_transaction(self):
        """Commit queue bookkeeping only; keep cluster/catalog mutations fenced.

        Shared catalog authority lets metadata readers progress. Its exclusive
        writers still exclude these claims/heartbeats. The private queue mutex
        serializes all lease selection and JSON updates; other infrastructure
        mutations retain their existing exclusive catalog transaction.
        """
        with self.engine.begin() as connection:
            with authority_read_scope(connection, True):
                if connection.dialect.name=='sqlite':
                    connection.exec_driver_sql('BEGIN IMMEDIATE')
                authority_advisory_lock(connection,721411)
                if connection.dialect.name=='postgresql':
                    connection.exec_driver_sql('SELECT pg_advisory_xact_lock(721470)')
                yield InfrastructureRecords(DataRecords(connection))

    def claim(self, owner):
        # A queued job may still be fenced by a live/unknown operation for its
        # cluster. Check only for possible work before excluding catalog readers;
        # the writer transaction below always repeats the authoritative decision.
        with self.engine.connect() as c:
            pending=[json.loads(payload) for payload in c.execute(
                select(infra_jobs.c.payload).where(infra_jobs.c.status.in_(
                    ("queued", "running", "outcome-unknown")))).scalars()]
        expired=any(job['status']=='running' and job.get('lease',0)<time.time()
                    for job in pending)
        blocked={job['clusterId'] for job in pending
                 if job['status'] in ('running','outcome-unknown')}
        eligible=any(job['status']=='queued' and job['clusterId'] not in blocked
                     for job in pending)
        if not expired and not eligible:return None
        with self._lease_transaction() as records:
            jobs = sorted(
                records.jobs(statuses=("queued", "running", "outcome-unknown")),
                key=lambda j: j["requestedAt"],
            )
            for job in jobs:
                if job["status"] == "running" and job.get("lease", 0) < time.time():
                    job.update(
                        status="failed"
                        if job["action"] in ("backup", "copy-backup", "observe")
                        else "outcome-unknown",
                        error="Infrastructure worker lease expired; operation did not finish",
                        finishedAt=now().isoformat(),
                    )
                    records.save_job(job)
            for job in jobs:
                if job["status"] != "queued":
                    continue
                if any(
                    j["clusterId"] == job["clusterId"]
                    and j["status"] in ("running", "outcome-unknown")
                    for j in jobs
                ):
                    continue
                job.update(
                    status="running",
                    owner=owner,
                    fence=job.get("fence", 0) + 1,
                    lease=time.time() + 90,
                )
                records.save_job(job)
                return job
        return None

    def heartbeat(self, claim):
        with self._lease_transaction() as records:
            job = records.job(claim["id"])
            if (
                job.get("owner") != claim["owner"]
                or job.get("fence") != claim["fence"]
                or job["status"] != "running"
                or job.get("lease", 0) < time.time()
            ):
                return False
            job["lease"] = time.time() + 90
            records.save_job(job)
            return True

    def checkpoint(self, claim, encrypted):
        with self._lease_transaction() as records:
            job = records.job(claim["id"])
            if (
                job.get("owner") != claim["owner"]
                or job.get("fence") != claim["fence"]
                or job["status"] != "running"
                or job.get("lease", 0) < time.time()
            ):
                raise DomainError("conflict", "Infrastructure lease lost")
            job["request"] = encrypted
            records.save_job(job)

    def finish(self, claim, status, error=None):
        # Success and non-placement failure only update the queue record. A
        # failed apply/restore also changes cluster phase: inspect its STORED
        # action, then close the read scope and revalidate under catalog writer
        # authority. Never upgrade shared catalog locks or trust a claim hint.
        for catalog_writer in (False, True):
            scope = self.transaction if catalog_writer else self._lease_transaction
            with scope() as records:
                job = records.job(claim["id"])
                if (
                    job.get("owner") != claim["owner"]
                    or job.get("fence") != claim["fence"]
                    or job["status"] != "running"
                    or job.get("lease", 0) < time.time()
                ):
                    return False
                failed_placement = status != "succeeded" and job["action"] in ("apply", "restore")
                if failed_placement and not catalog_writer:
                    continue
                if failed_placement:
                    cluster = records.catalog.one("clusters", job["clusterId"])
                    records.catalog.save(
                        "clusters",
                        cluster.model_copy(update={"phase": "failed", "updatedAt": now()}),
                    )
                job.update(
                    status=status,
                    error=error,
                    finishedAt=now().isoformat(),
                    owner=None,
                    lease=0,
                )
                records.save_job(job)
                if job["actorId"] != "service:observe":
                    records.catalog.event(
                        job["actorId"], job["clusterId"], "infra." + status, job["id"]
                    )
                return True

    def cleanup_observations(self):
        from datetime import timedelta
        from sqlalchemy import cast, JSON, func

        with self.transaction() as records:
            payload = infra_jobs.c.payload
            if self.engine.dialect.name == "postgresql":
                document = cast(payload, JSON)
                actor = document.op("->>")("actorId")
                requested = document.op("->>")("requestedAt")
            else:
                actor = func.json_extract(payload, "$.actorId")
                requested = func.json_extract(payload, "$.requestedAt")
            ids = (
                records.connection.execute(
                    select(infra_jobs.c.id)
                    .where(
                        infra_jobs.c.status.in_(["succeeded", "failed", "cancelled"]),
                        actor == "service:observe",
                        requested < (now() - timedelta(hours=1)).isoformat(),
                    )
                    .limit(2000)
                )
                .scalars()
                .all()
            )
            if ids:
                records.connection.execute(
                    delete(infra_jobs).where(infra_jobs.c.id.in_(ids))
                )
