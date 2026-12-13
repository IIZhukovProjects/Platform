"""Catalog and encrypted access queue; all external results are domain models/primitives."""

from contextlib import contextmanager
from datetime import datetime, timezone
import time
from uuid import uuid4
from sqlalchemy import (
    Table,
    Column,
    String,
    Text,
    Float,
    Integer,
    JSON,
    BigInteger,
    DateTime,
    case,
    cast,
    func,
    literal,
    ForeignKey,
    CheckConstraint,
    select,
    insert,
    update,
    delete,
)
from sqlalchemy.exc import IntegrityError
from platform_backend.infrastructure.trace_jobs import remember
from platform_backend.infrastructure.database import metadata
from platform_backend.common.errors import DomainError
from .models import Cluster, Connection, Resource, AccessJob, DataAudit
from .wakeup import CHANNEL as ACCESS_WAKE_CHANNEL


def table(name, *extra):
    return Table(
        name,
        metadata,
        Column("id", String, primary_key=True),
        Column("payload", Text, nullable=False),
        *extra,
    )


clusters = table("data_clusters")
connections = table(
    "data_connections", Column("cluster_id", ForeignKey(clusters.c.id), nullable=False)
)
resources = table(
    "data_resources",
    Column("cluster_id", ForeignKey(clusters.c.id), nullable=False),
    Column("read_connection_id", ForeignKey(connections.c.id)),
    Column("write_connection_id", ForeignKey(connections.c.id)),
)
bindings = Table(
    "data_scope_bindings",
    metadata,
    Column("id", String, primary_key=True),
    Column("cluster_id", ForeignKey(clusters.c.id)),
    Column("resource_id", ForeignKey(resources.c.id)),
    Column("project_id", ForeignKey("catalog_projects.id"), nullable=False),
    Column("application_id", ForeignKey("catalog_applications.id")),
    Column("environment_id", ForeignKey("catalog_environments.id")),
    Column("service_id", ForeignKey("catalog_services.id")),
    CheckConstraint(
        "(cluster_id IS NULL) != (resource_id IS NULL)", name="data_scope_owner"
    ),
)
jobs = table(
    "data_access_jobs",
    Column("resource_id", ForeignKey(resources.c.id), nullable=False),
    Column("status", String, nullable=False, index=True),
    Column("requested", Float, nullable=False),
    Column("owner", String),
    Column("fence", Integer, nullable=False, default=0),
    Column("lease", Float),
    Column("input", Text),
    Column("result", Text),
    Column("expires", Float),
    Column("idem", String, unique=True),
    Column("digest", String, nullable=False),
)
infra_jobs = table(
    "data_infra_jobs",
    Column("cluster_id", ForeignKey(clusters.c.id), nullable=False),
    Column("status", String, nullable=False, index=True),
)
audit = table("data_audit")
TABLES = [clusters, connections, resources, bindings, jobs, infra_jobs, audit]
ENTITIES = {
    "clusters": (clusters, Cluster),
    "connections": (connections, Connection),
    "resources": (resources, Resource),
}


def ident(prefix):
    return prefix + "_" + uuid4().hex


def now():
    return datetime.now(timezone.utc)


class Records:
    def __init__(self, connection):
        self.connection = connection

    def disable_backup_policies(self, cluster_id):
        from .infra_repository import policies
        from .models import BackupPolicy

        for payload in self.connection.execute(
            select(policies.c.payload).where(policies.c.cluster_id == cluster_id)
        ).scalars():
            policy = BackupPolicy.model_validate_json(payload)
            if policy.enabled:
                disabled = policy.model_copy(
                    update={
                        "enabled": False,
                        "revision": policy.revision + 1,
                        "updatedAt": now(),
                    }
                )
                self.connection.execute(
                    update(policies)
                    .where(policies.c.id == policy.id)
                    .values(payload=disabled.model_dump_json())
                )

    def backup_consumers(self, resource_ids):
        from .infra_repository import targets
        from .models import BackupTarget

        return [
            target.id
            for payload in self.connection.execute(select(targets.c.payload)).scalars()
            if (target := BackupTarget.model_validate_json(payload)).resourceId
            in resource_ids
            and target.status == "active"
        ]

    def all(self, kind, *, cluster_id=None):
        table, model = ENTITIES[kind]
        query = select(table.c.payload).order_by(table.c.id)
        if cluster_id is not None:
            query = query.where(table.c.cluster_id == cluster_id)
        return [model.model_validate_json(p) for p in self.connection.scalars(query)]

    def by_ids(self, kind, identifiers):
        table, model = ENTITIES[kind]
        if not identifiers:
            return {}
        values = self.connection.scalars(
            select(table.c.payload).where(table.c.id.in_(identifiers))
        )
        entities = (model.model_validate_json(p) for p in values)
        return {entity.id: entity for entity in entities}

    def resources_using_read_connection(self, connection_id):
        query = select(resources.c.payload).where(resources.c.read_connection_id == connection_id)
        return [Resource.model_validate_json(value) for value in self.connection.scalars(query)]

    def one(self, kind, identifier):
        table, model = ENTITIES[kind]
        p = self.connection.execute(
            select(table.c.payload).where(table.c.id == identifier)
        ).scalar_one_or_none()
        if p is None:
            raise DomainError("not_found", "Data resource not found")
        return model.model_validate_json(p)

    def has_instances(self, cluster_id):
        from .infra_repository import nodes

        return (
            self.connection.execute(
                select(nodes.c.id).where(nodes.c.cluster_id == cluster_id).limit(1)
            ).first()
            is not None
        )

    def validate_scopes(self, scopes):
        # Public catalog records share this transaction and lock with project writes.
        from platform_backend.modules.projects.repository import (
            Records as CatalogRecords,
        )

        catalog = CatalogRecords(self.connection)
        signatures = set()
        for scope in scopes:
            catalog.one("projects", scope.projectId)
            if (
                scope.applicationId
                and catalog.one("applications", scope.applicationId).projectId
                != scope.projectId
            ):
                raise DomainError(
                    "invalid_input", "Application belongs to another project"
                )
            for kind, id in (
                ("environments", scope.environmentId),
                ("services", scope.serviceId),
            ):
                if id and catalog.one(kind, id).applicationId != scope.applicationId:
                    raise DomainError(
                        "invalid_input",
                        "Scope resources belong to different applications",
                    )
            signature = scope.model_dump_json()
            if signature in signatures:
                raise DomainError("invalid_input", "Duplicate binding")
            signatures.add(signature)

    def save(self, kind, model, new=False):
        table, _ = ENTITIES[kind]
        values = {"payload": model.model_dump_json()}
        if kind != "clusters":
            values["cluster_id"] = model.clusterId
        if kind == "resources":
            values.update(
                read_connection_id=model.readConnectionId,
                write_connection_id=model.writeConnectionId,
            )
        stmt = (
            insert(table).values(id=model.id)
            if new
            else update(table).where(table.c.id == model.id)
        )
        self.connection.execute(stmt.values(**values))
        if kind in ("clusters", "resources"):
            column = "cluster_id" if kind == "clusters" else "resource_id"
            self.connection.execute(
                delete(bindings).where(bindings.c[column] == model.id)
            )
            for scope in model.bindings:
                self.connection.execute(
                    insert(bindings).values(
                        id=ident("ds"),
                        **{column: model.id},
                        project_id=scope.projectId,
                        application_id=scope.applicationId,
                        environment_id=scope.environmentId,
                        service_id=scope.serviceId,
                    )
                )
        return model

    def event(self, actor, entity, action, job=None):
        event = DataAudit(
            id=ident("da"),
            actorId=actor,
            entityId=entity,
            action=action,
            createdAt=now(),
            jobId=job,
        )
        self.connection.execute(
            insert(audit).values(id=event.id, payload=event.model_dump_json())
        )

    def idempotent(self, key, digest):
        row = (
            self.connection.execute(select(jobs).where(jobs.c.idem == key))
            .mappings()
            .first()
        )
        if row:
            if row["digest"] != digest:
                raise DomainError(
                    "conflict", "Idempotency-Key already used for another request"
                )
            return AccessJob.model_validate_json(row["payload"])
        return None

    def enqueue(self, job, encrypted, key, digest):
        statement = insert(jobs).values(
            id=job.id,
            resource_id=job.resourceId,
            status="queued",
            requested=time.time(),
            payload=job.model_dump_json(),
            input=encrypted,
            idem=key,
            digest=digest,
            fence=0,
        )
        if self.connection.dialect.name == "postgresql":
            # Signal on commit without adding a separate network round trip.
            statement = statement.returning(func.pg_notify(ACCESS_WAKE_CHANNEL, ""))
        self.connection.execute(statement)
        remember(self.connection, job.id)

    def events(self):
        # Limit the database result before decoding a potentially large history.
        if self.connection.dialect.name == "sqlite":
            value = func.json_extract(audit.c.payload, "$.createdAt")
            # SQLite date functions round fractional seconds to milliseconds.
            # Convert the whole, timezone-aware second separately and add exact
            # microseconds, so LIMIT cannot drop newer events in that interval.
            suffix = case((func.substr(value, -1) == "Z", "Z"), else_=func.substr(value, -6))
            whole = func.substr(value, 1, 19).op("||")(suffix)
            seconds = cast(func.strftime("%s", whole), BigInteger)
            fraction = cast(literal("0").op("||")(func.substr(value, 20)), Float)
            micros = case(
                (func.substr(value, 20, 1) == ".", cast(func.round(fraction * 1000000), BigInteger)),
                else_=0,
            )
            created = seconds * 1000000 + micros
        else:
            created = cast(
                cast(audit.c.payload, JSON)["createdAt"].as_string(), DateTime(timezone=True)
            )
        payloads = self.connection.scalars(
            select(audit.c.payload).order_by(created.desc(), audit.c.id.desc()).limit(200)
        )
        return list(reversed([DataAudit.model_validate_json(p) for p in payloads]))

    def job_row(self, identifier, *, include_result=True):
        # Status polling still needs the legacy encrypted input, but never the result.
        fields = select(jobs) if include_result else select(jobs.c.payload, jobs.c.input)
        row = (
            self.connection.execute(fields.where(jobs.c.id == identifier))
            .mappings()
            .first()
        )
        if row is None:
            raise DomainError("not_found", "Data job not found")
        return dict(row)

    def job(self, identifier):
        return AccessJob.model_validate_json(self.job_row(identifier)["payload"])

    def save_job(self, job, **columns):
        self.connection.execute(
            update(jobs)
            .where(jobs.c.id == job.id)
            .values(payload=job.model_dump_json(), status=job.status, **columns)
        )


class DataRepository:
    def __init__(self, engine):
        self.engine = engine

    def public_s3_connection(self, connection_id, bucket):
        with self.engine.connect() as conn:
            records = Records(conn)
            public = next((
                item for item in records.resources_using_read_connection(connection_id)
                if item.name == bucket and item.kind == "s3-bucket" and item.publicRead
                and not item.platformInternal and item.status == "registered"
            ), None)
            if public:
                connection = records.one("connections", connection_id)
                cluster = records.one("clusters", public.clusterId)
                if (
                    cluster.kind == "s3" and cluster.phase != "archived"
                    and connection.clusterId == cluster.id and connection.purpose == "browsing-read"
                    and connection.database == bucket
                ):
                    return connection
        raise DomainError("not_found", "Public object not found")

    @contextmanager
    def read_transaction(self):
        """UI metadata reads never join the global catalog writer queue."""
        with self.engine.connect() as connection:
            yield Records(connection)

    @contextmanager
    def transaction(self):
        try:
            with self.engine.begin() as connection:
                if self.engine.dialect.name == "postgresql":
                    connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721411)")
                elif self.engine.dialect.name == "sqlite":
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                yield Records(connection)
        except IntegrityError:
            raise DomainError(
                "conflict", "Data resource is referenced or request conflicts"
            ) from None

    def claim(self, owner):
        with self.engine.connect() as c:
            if c.execute(select(jobs.c.id).where(
                    jobs.c.status.in_(["queued", "running", "cancel-requested"])).limit(1)).first() is None:
                return None
        with self.transaction() as records:
            rows = (
                records.connection.execute(
                    select(jobs)
                    .where(jobs.c.status.in_(["queued", "running", "cancel-requested"]))
                    .order_by(jobs.c.requested)
                )
                .mappings()
                .all()
            )
            for row in rows:
                job = AccessJob.model_validate_json(row["payload"])
                if job.status != "queued":
                    if (row["lease"] or 0) > time.time():
                        continue
                    status = "outcome-unknown" if job.write else "failed"
                    records.save_job(
                        job.model_copy(
                            update={
                                "status": status,
                                "error": "Worker lease expired; operation was not replayed",
                                "finishedAt": now(),
                            }
                        ),
                        input=None,
                        result=None,
                        owner=None,
                    )
                    continue
                active = [
                    r
                    for r in rows
                    if r["resource_id"] == row["resource_id"]
                    and r["status"] in ("running", "cancel-requested")
                    and (r["lease"] or 0) > time.time()
                ]
                if len(active) >= 4 or (
                    job.write
                    and any(
                        AccessJob.model_validate_json(r["payload"]).write
                        for r in active
                    )
                ):
                    continue
                job = job.model_copy(update={"status": "running"})
                fence = row["fence"] + 1
                records.save_job(job, owner=owner, fence=fence, lease=time.time() + 45)
                return {
                    **dict(row),
                    "payload": job.model_dump_json(),
                    "owner": owner,
                    "fence": fence,
                }
        return None

    def heartbeat(self, claim):
        with self.transaction() as records:
            row = records.job_row(claim["id"])
            if (
                row["owner"] != claim["owner"]
                or row["fence"] != claim["fence"]
                or (row["lease"] or 0) <= time.time()
                or row["status"] != "running"
            ):
                return False
            records.connection.execute(
                update(jobs)
                .where(jobs.c.id == row["id"])
                .values(lease=time.time() + 45)
            )
            return True

    def finish(self, claim, status, *, result=None, error=None):
        with self.transaction() as records:
            row = records.job_row(claim["id"])
            if (
                row["owner"] != claim["owner"]
                or row["fence"] != claim["fence"]
                or (row["lease"] or 0) <= time.time()
                or row["status"] not in ("running", "cancel-requested")
            ):
                return False
            job = AccessJob.model_validate_json(row["payload"])
            if row["status"] == "cancel-requested" and status != "succeeded":
                status = "outcome-unknown" if job.write else "cancelled"
            expires = time.time() + 900
            job = job.model_copy(
                update={
                    "status": status,
                    "error": error,
                    "finishedAt": now(),
                    "expiresAt": datetime.fromtimestamp(expires, timezone.utc),
                    "resultAvailable": result is not None,
                }
            )
            records.save_job(
                job, result=result, input=None, expires=expires, owner=None, lease=None
            )
            records.event(job.actorId, job.resourceId, status, job.id)
            return True

    def cleanup(self):
        # A negative retention poll changes no catalog authority. Close this
        # read before the existing writer path, which rechecks current expiry
        # after waiting and remains the only place that erases retained data.
        with self.engine.connect() as connection:
            if connection.execute(select(jobs.c.id).where(
                    jobs.c.expires < time.time(), jobs.c.result.is_not(None)
            ).limit(1)).first() is None:
                return
        with self.transaction() as records:
            for row in (
                records.connection.execute(
                    select(jobs).where(
                        jobs.c.expires < time.time(), jobs.c.result.is_not(None)
                    )
                )
                .mappings()
                .all()
            ):
                job = AccessJob.model_validate_json(row["payload"]).model_copy(
                    update={"resultAvailable": False}
                )
                records.save_job(job, result=None, input=None)


# InfrastructureRepository is lazily exposed to avoid import cycles in schema setup.
def infrastructure_repository(engine):
    from .infra_repository import InfrastructureRepository

    return InfrastructureRepository(engine)


def vps_data_consumers(engine, vps_id):
    from .infra_repository import InfrastructureRepository

    with InfrastructureRepository(engine).transaction() as records:
        return [n.id for n in records.all("nodes") if n.vpsId == vps_id] + [
            t.id
            for t in records.all("targets")
            if t.vpsId == vps_id and t.status == "active"
        ]
