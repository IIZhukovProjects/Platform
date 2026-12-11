"""Identity persistence; public results are primitive records, never SQL rows."""

from contextlib import contextmanager
from sqlalchemy import (
    Table,
    Column,
    String,
    Text,
    Float,
    Integer,
    BigInteger,
    Boolean,
    ForeignKey,
    UniqueConstraint,
    select,
    insert,
    update,
    delete,
    case,
    exists,
    true,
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

# Transactional security/config generation shared by all API replicas. Activity
# timestamps intentionally do not advance it (see migration 43 triggers).
security_state = Table(
    "identity_security_state", metadata,
    Column("id", Integer, primary_key=True),
    Column("namespace", String, nullable=False),
    Column("epoch", BigInteger, nullable=False),
    Column("generation", String, nullable=False),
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
        table = TABLES[kind]
        query = select(table)
        for key, value in filters.items():
            query = query.where(table.c[key] == value)
        row = self.connection.execute(query.order_by(table.c.id).limit(1)).mappings().first()
        return dict(row) if row is not None else None

    def session_user(self, digest, *, include_epoch=False):
        # Authentication and bootstrap need the same live session/user snapshot;
        # password hashes are only loaded by password verification paths.
        user_columns = [c for c in users.c if c.name != 'password_hash']
        columns = [
            *[c.label('session_' + c.name) for c in sessions.c],
            *[c.label('user_' + c.name) for c in user_columns],
        ]
        if include_epoch:
            columns += [security_state.c.namespace.label('security_namespace'),
                        security_state.c.epoch.label('security_epoch'),
                        security_state.c.generation.label('security_generation')]
        source = sessions.join(users, users.c.id == sessions.c.user_id)
        if include_epoch:
            source = source.join(security_state, true())
        query = select(*columns).select_from(source)
        if include_epoch:
            query = query.where(security_state.c.id == 1)
        row = self.connection.execute(query.where(
            sessions.c.token_hash == digest)).mappings().first()
        if row is None:
            return None
        result = (
            {c.name: row['session_' + c.name] for c in sessions.c},
            {c.name: row['user_' + c.name] for c in user_columns},
        )
        if include_epoch:
            result += ((row['security_namespace'], row['security_epoch'],
                        row['security_generation']),)
        return result

    def security_version(self):
        row = self.connection.execute(select(security_state.c.namespace,
            security_state.c.epoch, security_state.c.generation).where(
                security_state.c.id == 1)).one()
        return tuple(row)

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
    def read(self, *, security_snapshot=False, consistent_snapshot=False):
        with self.engine.connect() as connection:
            if consistent_snapshot and self.engine.dialect.name == 'postgresql':
                connection = connection.execution_options(isolation_level='REPEATABLE READ')
                connection.exec_driver_sql('SET TRANSACTION READ ONLY')
            elif consistent_snapshot and self.engine.dialect.name == 'sqlite':
                connection.exec_driver_sql('BEGIN')
            elif security_snapshot and self.engine.dialect.name == 'postgresql':
                # The final generation read must see concurrent committed
                # mutations, including when the engine defaults to RR.
                connection = connection.execution_options(isolation_level='READ COMMITTED')
            yield Records(connection)

    def touch_session(self, session, user_id, now, idle_seconds):
        # Activity is not an identity mutation: it must not queue behind the
        # platform-wide role/account writer lock. Lock the user before the
        # session, matching account/password changes; timestamps never go back.
        valid = (
            sessions.c.id == session['id'], sessions.c.user_id == user_id,
            sessions.c.last_seen_at == session['last_seen_at'],
            sessions.c.last_seen_at < now,
            sessions.c.last_seen_at >= now - idle_seconds,
            sessions.c.expires_at > now, sessions.c.revoked.is_(False),
        )
        with self.engine.connect() as connection:
            changed_user = connection.execute(update(users).where(
                users.c.id == user_id, users.c.status == 'active',
                exists(select(sessions.c.id).where(*valid)),
            ).values(last_seen_at=case(
                (users.c.last_seen_at.is_(None), now),
                (users.c.last_seen_at < now, now),
                else_=users.c.last_seen_at,
            )))
            if changed_user.rowcount:
                changed_session = connection.execute(update(sessions).where(*valid).values(last_seen_at=now))
                if changed_session.rowcount:
                    connection.commit()
                    return True
            # A concurrent activity/revocation won. Do not retain a partial
            # user update or resurrect an expired/revoked session.
            connection.rollback()
            return False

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
