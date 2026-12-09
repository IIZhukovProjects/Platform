"""Persist schema targets, append-only publications and hashed workload tokens."""

from contextlib import contextmanager

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    delete,
    func,
    insert,
    select,
)

from .models import ConfigCredential, ConfigRevision, ConfigTarget

targets = Table(
    "dynamic_config_targets",
    metadata,
    Column("id", String, primary_key=True),
    Column("service_id", ForeignKey("catalog_services.id"), nullable=False, index=True),
    Column(
        "environment_id",
        ForeignKey("catalog_environments.id"),
        nullable=False,
        index=True,
    ),
    Column("schema_version", String, nullable=False),
    Column("payload", Text, nullable=False),
    UniqueConstraint("service_id", "environment_id", "schema_version"),
)
publications = Table(
    "dynamic_config_publications",
    metadata,
    Column("target_id", ForeignKey(targets.c.id), primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("payload", Text, nullable=False),
)
credentials = Table(
    "dynamic_config_credentials",
    metadata,
    Column("id", String, primary_key=True),
    Column("target_id", ForeignKey(targets.c.id), nullable=False, index=True),
    Column("digest", String, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("created_by", String, nullable=False),
)
TABLES = (targets, publications, credentials)


def remove_for_catalog_resource(connection, kind, identity):
    if kind not in ("services", "environments"):
        return
    column = targets.c.service_id if kind == "services" else targets.c.environment_id
    ids = select(targets.c.id).where(column == identity)
    connection.execute(delete(credentials).where(credentials.c.target_id.in_(ids)))
    connection.execute(delete(publications).where(publications.c.target_id.in_(ids)))
    connection.execute(delete(targets).where(column == identity))


class ConfigRecords:
    def __init__(self, connection):
        self.connection = connection

    def all(self):
        query = select(targets.c.payload).order_by(targets.c.id)
        return [
            ConfigTarget.model_validate_json(row)
            for row in self.connection.scalars(query)
        ]

    def revisions(self, identities):
        ids = tuple(dict.fromkeys(identities))
        if not ids:
            return {}
        return dict(self.connection.execute(select(publications.c.target_id,
            func.max(publications.c.revision)).where(publications.c.target_id.in_(ids))
            .group_by(publications.c.target_id)).all())

    def target(self, ident):
        return self._target(select(targets.c.payload).where(targets.c.id == ident))

    def find(self, service, environment, version):
        return self._target(
            select(targets.c.payload).where(
                targets.c.service_id == service,
                targets.c.environment_id == environment,
                targets.c.schema_version == version,
            )
        )

    def _target(self, query):
        payload = self.connection.execute(query).scalar_one_or_none()
        return (
            ConfigTarget.model_validate_json(payload) if payload is not None else None
        )

    def add_target(self, target):
        self.connection.execute(
            insert(targets).values(
                id=target.id,
                service_id=target.serviceId,
                environment_id=target.environmentId,
                schema_version=target.schemaVersion,
                payload=target.model_dump_json(),
            )
        )

    def history(self, ident, *, limit=50, revision=None):
        query = select(publications.c.payload).where(publications.c.target_id == ident)
        if revision is not None:
            query = query.where(publications.c.revision == revision)
        query = query.order_by(publications.c.revision.desc()).limit(limit)
        return [
            ConfigRevision.model_validate_json(row)
            for row in self.connection.scalars(query)
        ]

    def add_revision(self, ident, revision):
        self.connection.execute(
            insert(publications).values(
                target_id=ident,
                revision=revision.revision,
                payload=revision.model_dump_json(),
            )
        )

    def credential(self, ident):
        return self.connection.execute(
            select(credentials.c.target_id, credentials.c.digest).where(
                credentials.c.id == ident
            )
        ).one_or_none()

    def credential_list(self, target):
        query = (
            select(
                credentials.c.id,
                credentials.c.created_at,
                credentials.c.created_by,
            )
            .where(credentials.c.target_id == target)
            .order_by(credentials.c.created_at.desc())
        )
        return [
            ConfigCredential(
                id=row.id, createdAt=row.created_at, createdBy=row.created_by
            )
            for row in self.connection.execute(query)
        ]

    def issue(self, target, credential, digest):
        self.connection.execute(
            insert(credentials).values(
                id=credential.id,
                target_id=target,
                digest=digest,
                created_at=credential.createdAt,
                created_by=credential.createdBy,
            )
        )

    def revoke(self, target, ident):
        result = self.connection.execute(
            delete(credentials).where(
                credentials.c.id == ident,
                credentials.c.target_id == target,
            )
        )
        if not result.rowcount:
            raise DomainError("not_found", "Configuration credential not found")


class ConfigRepository:
    def __init__(self, engine):
        self.engine = engine

    @contextmanager
    def transaction(self, *, write=False):
        with self.engine.begin() as connection:
            if write:
                if self.engine.dialect.name == "postgresql":
                    # Serialize with catalog updates and deletion.
                    connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721411)")
                elif self.engine.dialect.name == "sqlite":
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
            yield ConfigRecords(connection)
