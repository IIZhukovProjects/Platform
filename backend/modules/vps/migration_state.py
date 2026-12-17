"""Durable VPS migration plans and parent receipts; no runtime secrets."""

import json
import time
from contextlib import contextmanager
from uuid import uuid4

from sqlalchemy import Column, Float, String, Table, Text, insert, select, update

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata

plans = Table(
    "vps_migration_plans",
    metadata,
    Column("id", String, primary_key=True),
    Column("payload", Text, nullable=False),
)
operations = Table(
    "vps_migrations",
    metadata,
    Column("id", String, primary_key=True),
    Column("source", String, nullable=False),
    Column("target", String, nullable=False),
    Column("actor", String, nullable=False),
    Column("session", String),
    Column("idempotency", String, nullable=False, unique=True),
    Column("status", String, nullable=False),
    Column("payload", Text, nullable=False),
    Column("owner", String),
    Column("lease", Float, nullable=False, default=0),
    Column("created", Float, nullable=False),
)
locks = Table(
    "vps_migration_locks",
    metadata,
    Column("host", String, primary_key=True),
    Column("operation", String, nullable=False),
)
resources = Table(
    "vps_migration_resources",
    metadata,
    Column("resource", String, primary_key=True),
    Column("operation", String, nullable=False),
)
TABLES = (plans, operations, locks, resources)


@contextmanager
def transaction(engine):
    with engine.begin() as connection:
        if engine.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        elif engine.dialect.name == "postgresql":
            connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721448)")
        yield connection


def load(connection, table, identity):
    row = (
        connection.execute(select(table).where(table.c.id == identity))
        .mappings()
        .first()
    )
    if row is None:
        raise DomainError("not_found", "Migration record not found")
    return dict(row), json.loads(row["payload"])


class MigrationRecords:
    def __init__(self, engine):
        self.engine = engine

    def plan(self, value):
        with transaction(self.engine) as connection:
            connection.execute(
                insert(plans).values(id=value["id"], payload=json.dumps(value))
            )
        return value

    def get_plan(self, identity):
        with self.engine.connect() as connection:
            return load(connection, plans, identity)[1]

    def get(self, identity):
        with self.engine.connect() as connection:
            return load(connection, operations, identity)[1]

    def claim(self, owner):
        now = time.time()
        with transaction(self.engine) as connection:
            row = (
                connection.execute(
                    select(operations)
                    .where(
                        operations.c.status.in_(("queued", "running")),
                        operations.c.lease < now,
                    )
                    .order_by(operations.c.lease, operations.c.created)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            connection.execute(
                update(operations)
                .where(operations.c.id == row["id"])
                .values(
                    owner=owner,
                    lease=now + 90,
                    status="running",
                )
            )
            return dict(row)

    def checkpoint(self, identity, owner, payload):
        now = time.time()
        with transaction(self.engine) as connection:
            row, _ = load(connection, operations, identity)
            if row["owner"] != owner or row["lease"] < now:
                raise DomainError("conflict", "Migration lease lost")
            connection.execute(
                update(operations)
                .where(operations.c.id == identity)
                .values(
                    payload=json.dumps(payload),
                    status=payload["status"],
                    owner=None,
                    lease=now + 2 if payload["status"] == "running" else 0,
                )
            )

    def persist(self, identity, owner, payload):
        with transaction(self.engine) as connection:
            row, _ = load(connection, operations, identity)
            if row["owner"] != owner or row["lease"] < time.time():
                raise DomainError("conflict", "Migration lease lost")
            connection.execute(
                update(operations)
                .where(operations.c.id == identity)
                .values(
                    payload=json.dumps(payload),
                    status=payload["status"],
                )
            )

    def heartbeat(self, identity, owner):
        with self.engine.begin() as connection:
            return (
                connection.execute(
                    update(operations)
                    .where(
                        operations.c.id == identity,
                        operations.c.owner == owner,
                        operations.c.lease >= time.time(),
                    )
                    .values(lease=time.time() + 90)
                ).rowcount
                == 1
            )


def identifier(prefix):
    return prefix + "_" + uuid4().hex
