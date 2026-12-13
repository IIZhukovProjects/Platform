"""Catalog persistence and durable sync leases; public results are domain models."""

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import json
import time
from uuid import uuid4

from sqlalchemy import (
    Table,
    Column,
    String,
    Text,
    Integer,
    Float,
    ForeignKey,
    UniqueConstraint,
    Index,
    select,
    insert,
    update,
    delete,
    cast,
    exists,
    func,
    JSON,
    or_,
)
from sqlalchemy.exc import IntegrityError
from platform_backend.infrastructure.trace_jobs import remember
from platform_backend.infrastructure.database import metadata
from platform_backend.common.errors import DomainError
from .models import Project, Application, Repository, Environment, Service, SyncJob

projects = Table(
    "catalog_projects",
    metadata,
    Column("id", String, primary_key=True),
    Column("slug", String, nullable=False, unique=True),
    Column("observability_zone_id", ForeignKey("observability_zones.id")),
    Column("payload", Text, nullable=False),
)
repositories = Table(
    "catalog_repositories",
    metadata,
    Column("id", String, primary_key=True),
    Column("payload", Text, nullable=False),
    Column("next_sync_at", Float, nullable=False),
)
applications = Table(
    "catalog_applications",
    metadata,
    Column("id", String, primary_key=True),
    Column("project_id", ForeignKey(projects.c.id), nullable=False),
    Column("repository_id", ForeignKey(repositories.c.id), nullable=False, unique=True),
    Column("slug", String, nullable=False),
    Column("payload", Text, nullable=False),
    UniqueConstraint("project_id", "slug"),
)
environments = Table(
    "catalog_environments",
    metadata,
    Column("id", String, primary_key=True),
    Column("application_id", ForeignKey(applications.c.id), nullable=False),
    Column("kind", String, nullable=False),
    Column("payload", Text, nullable=False),
    UniqueConstraint("application_id", "kind"),
)
services = Table(
    "catalog_services",
    metadata,
    Column("id", String, primary_key=True),
    Column("application_id", ForeignKey(applications.c.id), nullable=False),
    Column("key", String, nullable=False),
    Column("payload", Text, nullable=False),
    UniqueConstraint("application_id", "key"),
)
jobs = Table(
    "catalog_sync_jobs",
    metadata,
    Column("id", String, primary_key=True),
    Column("repository_id", ForeignKey(repositories.c.id), nullable=False),
    Column("status", String, nullable=False),
    Column("payload", Text, nullable=False),
    Column("requested_at", Float, nullable=False),
    Column("repository_revision", Integer, nullable=False),
    Column("owner", String),
    Column("fence", Integer, nullable=False, default=0),
    Column("lease_until", Float),
)
Index("ix_catalog_jobs_claim", jobs.c.status, jobs.c.requested_at)
Index("ix_catalog_repositories_poll", repositories.c.next_sync_at)
TABLES = {
    "projects": (projects, Project),
    "applications": (applications, Application),
    "repositories": (repositories, Repository),
    "environments": (environments, Environment),
    "services": (services, Service),
    "jobs": (jobs, SyncJob),
}


def identifier(prefix):
    return prefix + "_" + uuid4().hex


def now():
    return datetime.now(timezone.utc)


class Records:
    def __init__(self, connection):
        self.connection = connection

    def all(self, kind, **filters):
        table, model = TABLES[kind]
        query = select(table.c.payload)
        for key, value in filters.items():
            query = query.where(table.c[key] == value)
        return [
            model.model_validate_json(row)
            for row in self.connection.execute(query.order_by(table.c.id)).scalars()
        ]

    def one(self, kind, identity):
        values = self.all(kind, id=identity)
        if not values:
            raise DomainError("not_found", "Catalog resource not found")
        return values[0]

    def save(self, entity, model, *, new=False, **columns):
        table, _ = TABLES[entity]
        values = dict(payload=model.model_dump_json(), **columns)
        if new:
            self.connection.execute(insert(table).values(id=model.id, **values))
        else:
            self.connection.execute(
                update(table).where(table.c.id == model.id).values(**values)
            )
        return model

    def remove(self, kind, identity):
        self.require_removable(kind, identity)
        self.connection.execute(
            delete(TABLES[kind][0]).where(TABLES[kind][0].c.id == identity)
        )

    def require_removable(self, kind, identity):
        from platform_backend.modules.documentation.repository import repository_in_use
        if kind == "repositories" and repository_in_use(self.connection, identity):
            raise DomainError("conflict", "Remove documentation configuration before deleting the repository")
        from platform_backend.modules.traffic.repository import resource_referenced

        if resource_referenced(self.connection, kind, identity):
            raise DomainError(
                "conflict",
                "Remove public proxy references and apply the configuration before deleting this resource",
            )
        from platform_backend.modules.dynamic_config.repository import require_no_catalog_configurations

        require_no_catalog_configurations(self.connection, kind, identity)
        if kind in ("services", "environments"):
            self.require_no_catalog_references(kind, identity)

    def require_no_catalog_references(self, kind, identity):
        from platform_backend.modules.data.repository import bindings
        from platform_backend.modules.delivery.repository import environments as delivery_environments
        from platform_backend.modules.network.egress_repository import Records as EgressRecords
        from platform_backend.modules.observability.repository import workload_identities
        from platform_backend.modules.secrets.repository import secrets

        field = "service_id" if kind == "services" else "environment_id"
        if kind == "services":
            state_ids = set(self.connection.scalars(
                select(environments.c.id)
                .join(services, services.c.application_id == environments.c.application_id)
                .where(services.c.id == identity)
            ))
        else:
            state_ids = {identity}
        state_query = select(delivery_environments.c.id, delivery_environments.c.payload)
        if kind == "environments":
            state_query = state_query.where(delivery_environments.c.id == identity)
        else:
            state_query = state_query.where(or_(
                delivery_environments.c.id.in_(state_ids),
                delivery_environments.c.id.not_in(select(environments.c.id)),
            ))
        for state_id, payload in self.connection.execute(state_query):
            state = json.loads(payload)
            active = state.get("active") or {}
            instances = active.get("instances")
            if active and (kind == "environments" or not isinstance(instances, list) or any(
                not isinstance(instance, dict) or not instance.get("serviceId") or instance["serviceId"] == identity
                for instance in instances
            )):
                raise DomainError("conflict", "Catalog resource is used by an active deployment")
            if state_id in state_ids and (state.get("operationId") or state.get("needsAttention")):
                raise DomainError("conflict", "Finish or reconcile the application deployment before deleting this resource")
        if self.connection.scalar(select(bindings.c.id).where(bindings.c[field] == identity).limit(1)) is not None:
            raise DomainError("conflict", "Remove data resource bindings before deleting this resource")
        if self.connection.scalar(select(workload_identities.c.id).where(
            workload_identities.c[field] == identity, workload_identities.c.revoked == 0
        ).limit(1)) is not None:
            raise DomainError("conflict", "Revoke workload identities before deleting this resource")

        model_field = "serviceId" if kind == "services" else "environmentId"
        _, policy = EgressRecords(self.connection).config()
        if policy and any(scope and scope.get(model_field) == identity
                          for scope in [*(policy.get("bindings") or ()), policy.get("controller")]):
            raise DomainError("conflict", "Remove managed egress references before deleting this resource")

        if self.connection.dialect.name == "postgresql":
            payload = cast(secrets.c.payload, JSON)
            scopes = func.json_array_elements(payload["bindings"]).table_valued("value")
            scope_id = cast(scopes.c.value, JSON)[model_field].as_string()
            status = payload["status"].as_string()
        else:
            scopes = func.json_each(secrets.c.payload, "$.bindings").table_valued("value")
            scope_id = func.json_extract(scopes.c.value, "$." + model_field)
            status = func.json_extract(secrets.c.payload, "$.status")
        secret_scope = select(1).select_from(scopes).where(scope_id == identity)
        if self.connection.scalar(select(secrets.c.id).where(
            func.coalesce(status, "active") != "archived", exists(secret_scope)
        ).limit(1)) is not None:
            raise DomainError("conflict", "Remove active secret bindings before deleting this resource")

    def observability_zone(self, project_id):
        row = self.connection.execute(
            select(projects.c.observability_zone_id).where(projects.c.id == project_id)
        ).one_or_none()
        if row is None:
            raise DomainError("not_found", "Project not found")
        return row[0]

    def assign_observability_zone(self, project_id, zone_id):
        self.observability_zone(project_id)
        self.connection.execute(
            update(projects)
            .where(projects.c.id == project_id)
            .values(observability_zone_id=zone_id)
        )

    def enqueue(self, repository_id, force=False, interval=600):
        repository = self.one("repositories", repository_id)
        active = self.all(
            "jobs", repository_id=repository_id, status="queued"
        ) + self.all("jobs", repository_id=repository_id, status="running")
        if active:
            job = active[0]
            if force and not job.force:
                job = job.model_copy(update={"force": True})
                self.save("jobs", job)
            return job
        job = SyncJob(
            id=identifier("sync"),
            repositoryId=repository_id,
            status="queued",
            force=force,
            requestedAt=now(),
        )
        self.save(
            "jobs",
            job,
            new=True,
            repository_id=repository_id,
            status="queued",
            requested_at=time.time(),
            repository_revision=repository.revision,
            fence=0,
        )
        remember(self.connection, job.id)
        self.save(
            "repositories",
            repository.model_copy(update={"syncStatus": "queued"}),
            next_sync_at=time.time() + interval,
        )
        return job


class ProjectRepository:
    def __init__(self, engine):
        self.engine = engine

    @contextmanager
    def read_transaction(self):
        with self.engine.connect() as connection:
            yield Records(connection)

    @contextmanager
    def transaction(self, *, check_delivery=False):
        try:
            with self.engine.begin() as connection:
                if self.engine.dialect.name == "postgresql":
                    if check_delivery:
                        # Delivery can read catalog authority while holding its writer lock.
                        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721413)")
                    connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721411)")
                elif self.engine.dialect.name == "sqlite":
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                yield Records(connection)
        except IntegrityError as exc:
            raise DomainError(
                "conflict", "Catalog resource already exists or is referenced"
            ) from exc

    def all(self, kind, *, connection=None, **filters):
        with (nullcontext(connection) if connection is not None else self.engine.connect()) as current:
            return Records(current).all(kind, **filters)

    def repositories_for_project(self, project_id):
        # Preserve application ordering, while fetching only this project's
        # repository payloads in one query instead of one checkout per app.
        query = select(repositories.c.payload).select_from(
            applications.outerjoin(repositories,
                repositories.c.id == applications.c.repository_id)
        ).where(applications.c.project_id == project_id).order_by(applications.c.id)
        with self.engine.connect() as connection:
            result = []
            for payload in connection.scalars(query):
                if payload is None:
                    raise DomainError("not_found", "Catalog resource not found")
                result.append(Repository.model_validate_json(payload))
            return result

    def one(self, kind, identity, *, connection=None):
        from platform_backend.infrastructure.metadata_reads import metadata_read
        with (nullcontext(connection) if connection is not None else self.engine.connect()) as current:
            read = lambda: Records(current).one(kind, identity)
            if kind not in ('projects', 'applications', 'environments', 'services'):
                return read()
            return metadata_read(current, ('catalog', kind, identity), read)

    def for_applications(self, kind, application_ids):
        """Fetch only catalog children of the already authorized applications."""
        table, model = TABLES[kind]
        if not application_ids:
            return []
        with self.engine.connect() as connection:
            return [model.model_validate_json(payload) for payload in connection.scalars(
                select(table.c.payload).where(table.c.application_id.in_(application_ids))
                .order_by(table.c.id))]

    def observability_projects(self):
        """Project metadata and assignment in one ordinary read checkout."""
        with self.engine.connect() as connection:
            return [(Project.model_validate_json(payload), zone_id)
                    for payload, zone_id in connection.execute(
                        select(projects.c.payload, projects.c.observability_zone_id)
                        .order_by(projects.c.id))]

    def names(self, kind, identities, *, connection=None):
        """Only requested display names; reuse the caller's read checkout."""
        import json
        ids = tuple(dict.fromkeys(identities))
        if not ids:
            return {}
        table, _ = TABLES[kind]
        with (nullcontext(connection) if connection is not None else self.engine.connect()) as current:
            return {identity: json.loads(payload)['name'] for identity, payload in current.execute(
                select(table.c.id, table.c.payload).where(table.c.id.in_(ids)))}

    def schedule(self, interval):
        # A negative poll does not change catalog/secret availability. Release
        # this connection before taking the existing writer path for real work.
        with self.engine.connect() as c:
            if c.execute(select(repositories.c.id).where(
                    repositories.c.next_sync_at <= time.time()).limit(1)).first() is None:
                return 0
        with self.transaction() as records:
            ids = (
                records.connection.execute(
                    select(repositories.c.id).where(
                        repositories.c.next_sync_at <= time.time()
                    )
                )
                .scalars()
                .all()
            )
            for ident in ids:
                records.enqueue(ident, interval=interval)
                records.connection.execute(
                    update(repositories)
                    .where(repositories.c.id == ident)
                    .values(next_sync_at=time.time() + interval)
                )
        return len(ids)

    def claim(self, owner, lease=90):
        with self.engine.connect() as c:
            if c.execute(select(jobs.c.id).where(
                    (jobs.c.status == "queued") | ((jobs.c.status == "running")
                    & (jobs.c.lease_until < time.time()))).limit(1)).first() is None:
                return None
        with self.transaction() as records:
            row = (
                records.connection.execute(
                    select(jobs)
                    .where(
                        (jobs.c.status == "queued")
                        | (
                            (jobs.c.status == "running")
                            & (jobs.c.lease_until < time.time())
                        )
                    )
                    .order_by(jobs.c.requested_at, jobs.c.id)
                    .limit(1)
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            job = SyncJob.model_validate_json(row["payload"]).model_copy(
                update={"status": "running"}
            )
            fence = row["fence"] + 1
            records.save(
                "jobs",
                job,
                status="running",
                owner=owner,
                fence=fence,
                lease_until=time.time() + lease,
            )
            repository = records.one("repositories", job.repositoryId)
            records.save(
                "repositories", repository.model_copy(update={"syncStatus": "running"})
            )
            return {
                "job": job,
                "repository": repository,
                "owner": owner,
                "fence": fence,
                "revision": row["repository_revision"],
            }

    def renew(self, claim, lease=90):
        with self.transaction() as records:
            return (
                records.connection.execute(
                    update(jobs)
                    .where(
                        jobs.c.id == claim["job"].id,
                        jobs.c.owner == claim["owner"],
                        jobs.c.fence == claim["fence"],
                        jobs.c.status == "running",
                        jobs.c.lease_until > time.time(),
                    )
                    .values(lease_until=time.time() + lease)
                ).rowcount
                == 1
            )

    def finish(self, claim, commit=None, discovered=None, warnings=(), error=None):
        with self.transaction() as records:
            row = (
                records.connection.execute(
                    select(jobs).where(jobs.c.id == claim["job"].id)
                )
                .mappings()
                .first()
            )
            if (
                not row
                or row["owner"] != claim["owner"]
                or row["fence"] != claim["fence"]
                or row["status"] != "running"
                or row["lease_until"] <= time.time()
            ):
                return False
            repository = records.one("repositories", claim["job"].repositoryId)
            job = SyncJob.model_validate_json(row["payload"])
            if repository.revision != claim["revision"]:
                records.save(
                    "jobs",
                    job.model_copy(
                        update={"status": "superseded", "finishedAt": now()}
                    ),
                    status="superseded",
                    lease_until=None,
                )
                records.enqueue(repository.id, force=True)
                return True
            if discovered is not None and not error:
                application = records.all("applications", repository_id=repository.id)[
                    0
                ]
                existing = records.all("services", application_id=application.id)
                by_key = {item.key: item for item in existing}
                if any(
                    item.key in by_key and by_key[item.key].source == "manual"
                    for item in discovered
                ):
                    error = "Manifest conflicts with a manually created service"
                else:
                    timestamp = now()
                    found = set()
                    for item in discovered:
                        found.add(item.key)
                        previous = by_key.get(item.key)
                        service = Service(
                            id=previous.id if previous else identifier("svc"),
                            applicationId=application.id,
                            key=item.key,
                            name=item.name,
                            description=item.description,
                            source="manifest",
                            sourcePath=item.sourcePath,
                            manifestPath=item.manifestPath,
                            definition=item.definition,
                            labels=previous.labels if previous else {},
                            createdAt=previous.createdAt if previous else timestamp,
                            updatedAt=timestamp,
                            revision=previous.revision + 1 if previous else 1,
                        )
                        records.save(
                            "services",
                            service,
                            new=previous is None,
                            application_id=application.id,
                            key=service.key,
                        )
                    for item in existing:
                        if (
                            item.source == "manifest"
                            and item.key not in found
                            and item.discoveryStatus != "missing"
                        ):
                            records.save(
                                "services",
                                item.model_copy(
                                    update={
                                        "discoveryStatus": "missing",
                                        "updatedAt": timestamp,
                                        "revision": item.revision + 1,
                                    }
                                ),
                            )
            status = "failed" if error else "succeeded"
            fields = dict(syncStatus=status, syncError=error, lastCheckedAt=now())
            if not error:
                fields.update(
                    lastCommit=commit,
                    lastSyncedAt=now(),
                    warnings=list(warnings)
                    if discovered is not None
                    else repository.warnings,
                )
            records.save("repositories", repository.model_copy(update=fields))
            job = job.model_copy(
                update={
                    "status": status,
                    "finishedAt": now(),
                    "commit": commit,
                    "changed": discovered is not None and not error,
                    "error": error,
                    "warnings": list(warnings),
                }
            )
            records.save("jobs", job, status=status, lease_until=None)
            return True
