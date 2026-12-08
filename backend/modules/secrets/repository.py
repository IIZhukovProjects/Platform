"""Transactional metadata, encrypted version storage and append-only audit."""

from contextlib import contextmanager
from sqlalchemy import (
    Table,
    Column,
    String,
    Text,
    Integer,
    ForeignKey,
    select,
    insert,
    update,
    event,
)
from platform_backend.infrastructure.database import metadata, authority_read_scope, authority_advisory_lock, authority_transaction
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import TextClause
from platform_backend.common.errors import DomainError
from .models import ManagedSecret, SecretVersion, SecretAudit

secrets = Table(
    "managed_secrets",
    metadata,
    Column("id", String, primary_key=True),
    Column("payload", Text, nullable=False),
)
versions = Table(
    "managed_secret_versions",
    metadata,
    Column("secret_id", ForeignKey(secrets.c.id), primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("payload", Text, nullable=False),
    Column("ciphertext", Text, nullable=False),
)
audit = Table(
    "managed_secret_audit",
    metadata,
    Column("id", String, primary_key=True),
    Column("secret_id", ForeignKey(secrets.c.id), nullable=False, index=True),
    Column("payload", Text, nullable=False),
)
TABLES = [secrets, versions, audit]


class SecretRecords:
    def __init__(self, connection):
        self.connection = connection

    def all(self):
        return [
            ManagedSecret.model_validate_json(p)
            for p in self.connection.execute(
                select(secrets.c.payload).order_by(secrets.c.id)
            ).scalars()
        ]

    def one(self, ident):
        from platform_backend.infrastructure.metadata_reads import metadata_read
        payload = metadata_read(self.connection, ('secret.metadata', ident), lambda:
            self.connection.execute(select(secrets.c.payload).where(secrets.c.id == ident)).scalar_one_or_none())
        if payload is None:
            raise DomainError("not_found", "Secret not found")
        return ManagedSecret.model_validate_json(payload)

    def save(self, model, new=False):
        statement = (
            insert(secrets).values(id=model.id)
            if new
            else update(secrets).where(secrets.c.id == model.id)
        )
        self.connection.execute(statement.values(payload=model.model_dump_json()))
        return model

    def add_version(self, ident, version, ciphertext):
        self.connection.execute(
            insert(versions).values(
                secret_id=ident,
                version=version.version,
                payload=version.model_dump_json(),
                ciphertext=ciphertext,
            )
        )

    def versions(self, ident):
        return [
            SecretVersion.model_validate_json(p)
            for p in self.connection.execute(
                select(versions.c.payload)
                .where(versions.c.secret_id == ident)
                .order_by(versions.c.version.desc())
            ).scalars()
        ]

    def encrypted(self, ident, version):
        row = self.connection.execute(
            select(versions.c.payload, versions.c.ciphertext).where(
                versions.c.secret_id == ident, versions.c.version == version
            )
        ).first()
        if row is None:
            raise DomainError("not_found", "Secret version not found")
        return SecretVersion.model_validate_json(row[0]), row[1]

    def record(self, event):
        self.connection.execute(
            insert(audit).values(
                id=event.id, secret_id=event.secretId, payload=event.model_dump_json()
            )
        )

    def events(self, ident):
        return [
            SecretAudit.model_validate_json(p)
            for p in self.connection.execute(
                select(audit.c.payload).where(audit.c.secret_id == ident)
            ).scalars()
        ]


class SecretRepository:
    def __init__(self, engine):
        self.engine = engine

    @contextmanager
    def read_transaction(self):
        """Freeze public metadata with readers, without committing or auditing.

        Secret/catalog writers still take the exclusive catalog barrier. This
        scope never reveals a value or caches an authorization decision.
        """
        with authority_transaction(self.engine, read_authority=True) as connection:
            if connection.dialect.name == "postgresql":
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            elif connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN")
            authority_advisory_lock(connection, 721411)
            yield SecretRecords(connection)

    @contextmanager
    def audited_read_transaction(self):
        """Freeze metadata with readers and commit only appended secret audits.

        This is a private read, not a pure authorization snapshot. Keep one
        connection and the shared catalog barrier through audit commit; catalog
        and credential writers still exclude it. Reject metadata DML, raw SQL
        and audit updates/deletes even if a future caller uses this scope badly.
        """
        def audit_only(connection, cursor, statement, parameters, context, executemany):
            compiled=getattr(context,'compiled',None)
            clause=getattr(compiled,'statement',None)
            allowed=clause is not None and (
                getattr(clause,'is_select',False)
                or getattr(clause,'is_insert',False) and getattr(clause,'table',None) is audit
            )
            if allowed and not any(
                isinstance(node,TextClause)
                or getattr(node,'is_dml',False) and not (node is clause and getattr(node,'table',None) is audit)
                for node in visitors.iterate(clause)
            ):return
            raise ValueError('Audited secret read permits typed reads and audit inserts only')
        with self.engine.begin() as connection:
            if connection.dialect.name=='sqlite':connection.exec_driver_sql('BEGIN IMMEDIATE')
            with authority_read_scope(connection,True):
                authority_advisory_lock(connection,721411)
                event.listen(connection,'before_cursor_execute',audit_only)
                try:yield SecretRecords(connection)
                finally:event.remove(connection,'before_cursor_execute',audit_only)

    @contextmanager
    def transaction(self, *, connection=None):
        if connection is not None:
            yield SecretRecords(connection)
            return
        with self.engine.begin() as connection:
            if self.engine.dialect.name == "postgresql":
                # Same lock as catalog writes: availability validation sees stable resources.
                connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721411)")
            elif self.engine.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            yield SecretRecords(connection)
