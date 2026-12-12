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
    BigInteger,
    Float,
    JSON,
    DateTime,
    cast,
    func,
    literal,
    case,
    and_,
    or_,
    exists,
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

    def page(self, *, projects, search, status, after, limit):
        """SQL filters and keyset run before LIMIT; no encrypted versions are read."""
        sqlite = self.connection.dialect.name == "sqlite"
        payload = secrets.c.payload if sqlite else cast(secrets.c.payload, JSON)

        def field(name):
            if sqlite:
                return func.json_extract(payload, '$.' + name)
            return payload[name].as_string()

        timestamp = field('createdAt')
        if sqlite:
            # SQLite's date functions keep only milliseconds. Convert whole
            # seconds with their original UTC offset and add the stored fraction.
            suffix = case((func.substr(timestamp, -1) == 'Z', 'Z'), else_=func.substr(timestamp, -6))
            whole = func.substr(timestamp, 1, 19).op('||')(suffix)
            seconds = cast(func.strftime('%s', whole), BigInteger)
            fraction = cast(literal('0').op('||')(func.substr(timestamp, 20)), Float)
            micros = case(
                (func.substr(timestamp, 20, 1) == '.', cast(func.round(fraction * 1000000), BigInteger)),
                else_=0,
            )
            created = seconds * 1000000 + micros
        else:
            created = cast(func.extract('epoch', cast(timestamp, DateTime(timezone=True))) * 1000000, BigInteger)
        query = select(secrets.c.id, secrets.c.payload, created.label('created_at'))
        if projects is not None:
            if not projects:
                return []
            if sqlite:
                bindings = func.json_each(payload, '$.bindings').table_valued('value')
                project = func.json_extract(bindings.c.value, '$.projectId')
            else:
                bindings = func.json_array_elements(payload['bindings']).table_valued('value')
                project = cast(bindings.c.value, JSON)['projectId'].as_string()
            binding_exists = select(literal(1)).select_from(bindings).where(project.in_(projects))
            query = query.where(exists(binding_exists.correlate(secrets)))
        if status:
            query = query.where(func.coalesce(field('status'), 'active') == status)
        if search:
            searchable = field('name').op('||')(literal(' ')).op('||')(
                func.coalesce(field('description'), ''),
            )
            # SQLite's builtin lower() is ASCII-only; match production Unicode
            # lower-case semantics without copying every metadata row to Python.
            if sqlite:
                self.connection.connection.driver_connection.create_function(
                    'platform_lower', 1, str.lower, deterministic=True,
                )
                lowered = func.platform_lower(searchable)
            else:
                lowered = func.lower(searchable)
            query = query.where(lowered.contains(search, autoescape=True))
        if after:
            query = query.where(or_(
                created < after['at'],
                and_(created == after['at'], secrets.c.id < after['id']),
            ))
        query = query.order_by(created.desc(), secrets.c.id.desc()).limit(limit + 1)
        rows = self.connection.execute(query).mappings()
        return [(ManagedSecret.model_validate_json(row['payload']), row['created_at']) for row in rows]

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
