"""Identity persistence; public results are primitive records, never SQL rows."""

from contextlib import contextmanager
from sqlalchemy import (
    Table,
    Column,
    String,
    Text,
    Float,
    Integer,
    Boolean,
    ForeignKey,
    UniqueConstraint,
    select,
    insert,
    update,
    delete,
)
from platform_backend.infrastructure.database import metadata

users = Table(
    "identity_users",
    metadata,
    Column("id", String, primary_key=True),
    Column("email", String, unique=True, nullable=True),
    Column("login", String, unique=True, nullable=True),
    Column("name", String, nullable=False),
    Column("password_hash", Text),
    Column("status", String, nullable=False),
    Column("is_admin", Boolean, nullable=False, server_default="false"),
    Column("telegram_id", String, unique=True),
    Column("telegram_username", String),
    Column("email_verified", Boolean, nullable=False, server_default="false"),
    Column("created_at", Float, nullable=False),
    Column("last_seen_at", Float),
    Column("revision", Integer, nullable=False, server_default="1"),
)
roles = Table(
    "identity_roles",
    metadata,
    Column("id", String, primary_key=True),
    Column("key", String, unique=True, nullable=False),
    Column("name", String, nullable=False),
    Column("description", Text, nullable=False),
    Column("permissions", Text, nullable=False),
    Column("scope_types", Text, nullable=False),
    Column("built_in", Boolean, nullable=False),
)
memberships = Table(
    "identity_memberships",
    metadata,
    Column("id", String, primary_key=True),
    Column("user_id", ForeignKey(users.c.id), nullable=False),
    Column("role_id", ForeignKey(roles.c.id), nullable=False),
    Column("scope_type", String, nullable=False),
    Column("project_id", String, nullable=False, server_default=""),
    Column("status", String, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("revision", Integer, nullable=False, server_default="1"),
    UniqueConstraint("user_id", "role_id", "scope_type", "project_id"),
)
sessions = Table(
    "identity_sessions",
    metadata,
    Column("id", String, primary_key=True),
    Column("user_id", ForeignKey(users.c.id), nullable=False),
    Column("token_hash", String, unique=True, nullable=False),
    Column("csrf", String, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("expires_at", Float, nullable=False),
    Column("last_seen_at", Float, nullable=False),
    Column("revoked", Boolean, nullable=False, server_default="false"),
)
invitations = Table(
    "identity_invitations",
    metadata,
    Column("id", String, primary_key=True),
    Column("user_id", ForeignKey(users.c.id)),
    Column("token_hash", String, unique=True, nullable=False),
    Column("email", String),
    Column("delivery", String, nullable=False),
    Column("purpose", String, nullable=False),
    Column("grants", Text, nullable=False),
    Column("created_by", String, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("expires_at", Float, nullable=False),
    Column("consumed_at", Float),
    Column("revoked", Boolean, nullable=False, server_default="false"),
)
attempts = Table(
    "identity_login_attempts",
    metadata,
    Column("id", String, primary_key=True),
    Column("count", Integer, nullable=False),
    Column("window_at", Float, nullable=False),
)
proofs = Table(
    "identity_telegram_proofs",
    metadata,
    Column("id", String, primary_key=True),
    Column("created_at", Float, nullable=False),
)
audit = Table(
    "identity_audit",
    metadata,
    Column("id", String, primary_key=True),
    Column("actor_id", String),
    Column("action", String, nullable=False),
    Column("target_id", String),
    Column("created_at", Float, nullable=False),
)
TABLES = dict(
    users=users,
    roles=roles,
    memberships=memberships,
    sessions=sessions,
    invitations=invitations,
    attempts=attempts,
    proofs=proofs,
    audit=audit,
)


class Records:
    def __init__(self, connection):
        self.connection = connection

    def all(self, kind, **filters):
        table = TABLES[kind]
        query = select(table)
        for key, value in filters.items():
            query = query.where(table.c[key] == value)
        return [
            dict(row)
            for row in self.connection.execute(query.order_by(table.c.id)).mappings()
        ]

    def one(self, kind, **filters):
        values = self.all(kind, **filters)
        return values[0] if values else None

    def role_grants(self, user_id):
        query = select(memberships.c.scope_type, memberships.c.project_id,
            roles.c.key.label('role_key'), roles.c.permissions).join(
                roles, roles.c.id == memberships.c.role_id).where(
                    memberships.c.user_id == user_id, memberships.c.status == 'active').order_by(memberships.c.id)
        return [dict(row) for row in self.connection.execute(query).mappings()]

    def roles_by_id(self, ids):
        if not ids:
            return {}
        return {r['id']: dict(r) for r in self.connection.execute(
            select(roles).where(roles.c.id.in_(ids))).mappings()}

    def add(self, kind, **values):
        self.connection.execute(insert(TABLES[kind]).values(**values))
        return values

    def change(self, kind, identity, **values):
        table = TABLES[kind]
        self.connection.execute(
            update(table).where(table.c.id == identity).values(**values)
        )

    def remove(self, kind, identity):
        table = TABLES[kind]
        self.connection.execute(delete(table).where(table.c.id == identity))


class IdentityRepository:
    def __init__(self, engine):
        self.engine = engine

    @contextmanager
    def transaction(self):
        with self.engine.begin() as connection:
            if self.engine.dialect.name == "postgresql":
                connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721410)")
            elif self.engine.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            yield Records(connection)

    @contextmanager
    def read(self):
        with self.engine.connect() as connection:
            yield Records(connection)

    def role_grants(self, user_id):
        with self.read() as records:
            return records.role_grants(user_id)

    def all(self, kind, **filters):
        with self.engine.connect() as connection:
            return Records(connection).all(kind, **filters)

    def one(self, kind, **filters):
        with self.engine.connect() as connection:
            return Records(connection).one(kind, **filters)

    def principal(self, user_id):
        from .access import principal_for
        from platform_backend.common.errors import DomainError
        with self.engine.connect() as connection:
            records = Records(connection)
            user = records.one("users", id=user_id)
            if not user or user["status"] != "active":
                raise DomainError("forbidden", "User is no longer active")
            return principal_for(records, user)
