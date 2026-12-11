"""Shared persistent device leases, gateway identity and request journal."""

from contextlib import contextmanager

from platform_backend.infrastructure.database import metadata
from sqlalchemy import (
    Boolean,
    Column,
    Float,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    insert,
    select,
    update,
)


def delivery_safety_configuration(connection):
    """Current authoritative internet configuration on the caller's checkout."""
    from .egress_repository import Records
    from .egress_contracts import InternetConfiguration
    revision, raw = Records(connection).config()
    return revision, InternetConfiguration.model_validate(raw) if raw else None


devices = Table(
    "network_devices",
    metadata,
    Column("id", String, primary_key=True),
    Column("user_id", ForeignKey("identity_users.id"), nullable=False),
    Column("session_id", ForeignKey("identity_sessions.id"), nullable=False),
    Column("name", String, nullable=False),
    Column("public_key", String, unique=True, nullable=False),
    Column("address", String, unique=True, nullable=False),
    Column("revoked", Boolean, nullable=False),
    Column("expires_at", Float, nullable=False),
)
gateway = Table(
    "network_gateway",
    metadata,
    Column("id", String, primary_key=True),
    Column("private_key", Text, nullable=False),
    Column("public_key", String, nullable=False),
)
audit = Table(
    "network_request_audit",
    metadata,
    Column("id", String, primary_key=True),
    Column("actor_user_id", String, index=True),
    Column("device_id", String),
    Column("source_ip", String),
    Column("method", String, nullable=False),
    Column("route", String, nullable=False),
    Column("target_id", String, index=True),
    Column("status", Integer),
    Column("operation_id", String),
    Column("created_at", Float, nullable=False, index=True),
    Column("finished_at", Float),
)


class Records:
    def __init__(self, connection):
        self.connection = connection

    def all(self):
        return [dict(x) for x in self.connection.execute(select(devices)).mappings()]

    def key(self):
        row = self.connection.execute(select(gateway)).mappings().first()
        return dict(row) if row else None

    def save_key(self, private, public):
        self.connection.execute(
            insert(gateway).values(id="gateway", private_key=private, public_key=public)
        )

    def save(self, values, new=False):
        statement = (
            insert(devices)
            if new
            else update(devices).where(devices.c.id == values["id"])
        )
        self.connection.execute(statement.values(**values))
        return dict(values)


class NetworkRepository:
    def __init__(self, engine):
        self.engine = engine

    @contextmanager
    def transaction(self):
        with self.engine.begin() as c:
            if self.engine.dialect.name == "postgresql":
                c.exec_driver_sql("SELECT pg_advisory_xact_lock(721419)")
            elif self.engine.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
            yield Records(c)

    def journal(self, **values):
        with self.engine.begin() as c:
            c.execute(insert(audit).values(**values))

    def finish(self, id, status, finished_at, operation_id=None):
        with self.engine.begin() as c:
            c.execute(
                update(audit)
                .where(audit.c.id == id)
                .values(
                    status=status, finished_at=finished_at, operation_id=operation_id
                )
            )

    def events(self, user_id=None, limit=100):
        with self.engine.connect() as c:
            query = select(audit)
            if user_id is not None:
                query = query.where(audit.c.actor_user_id == user_id)
            return [
                dict(x)
                for x in c.execute(
                    query.order_by(audit.c.created_at.desc(), audit.c.id).limit(limit)
                ).mappings()
            ]
