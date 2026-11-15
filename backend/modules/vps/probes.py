"""A shared polling schedule with one short lease per VPS."""

from uuid import uuid4

from platform_backend.infrastructure.database import metadata
from sqlalchemy import (
    Column,
    Float,
    ForeignKey,
    String,
    Table,
    exists,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .repository import hosts
from .state_repository import agents

probes = Table(
    "control_vps_probes",
    metadata,
    Column(
        "host_id",
        String,
        ForeignKey("control_hosts.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("next_at", Float, nullable=False),
    Column("lease_token", String),
    Column("last_error", String),
)


INTERVAL = 15
LEASE = 60


def claim_probe(store):
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        now = store.lease_time(connection)
        revoked = exists(
            select(agents.c.id).where(
                agents.c.host_id == hosts.c.id,
                or_(agents.c.status == "revoked", agents.c.desired_status == "revoked"),
            )
        )
        target = (
            connection.execute(
                select(hosts)
                .outerjoin(probes, hosts.c.id == probes.c.host_id)
                .where(
                    hosts.c.status == "ready",
                    ~revoked,
                    or_(probes.c.next_at.is_(None), probes.c.next_at <= now),
                )
                .order_by(probes.c.next_at.asc().nullsfirst(), hosts.c.id)
                .limit(1)
            )
            .mappings()
            .first()
        )
        if not target:
            return None
        insert = (
            sqlite_insert if connection.dialect.name == "sqlite" else postgresql_insert
        )
        connection.execute(
            insert(probes)
            .values(host_id=target["id"], next_at=0)
            .on_conflict_do_nothing()
        )
        token = uuid4().hex
        reserved = connection.execute(
            update(probes)
            .where(probes.c.host_id == target["id"], probes.c.next_at <= now)
            .values(lease_token=token, next_at=now + LEASE)
        )
        if not reserved.rowcount:
            return None
        return {"host": dict(target), "token": token, "startedAt": now}


def finish_probe(store, probe, observation=None, *, error=None):
    from .queries import write_snapshot
    from .state_repository import ensure_agent

    host = probe["host"]
    if observation is not None:
        ensure_agent(store, host["id"])
    with store.engine.begin() as connection:
        now = store.lease_time(connection)
        released = connection.execute(
            update(probes)
            .where(
                probes.c.host_id == host["id"],
                probes.c.lease_token == probe["token"],
                probes.c.next_at >= now,
            )
            .values(
                next_at=max(now, probe["startedAt"] + INTERVAL),
                lease_token=None,
                last_error=error,
            )
        )
        if released.rowcount and observation is not None:
            write_snapshot(store, connection, host, observation)
        return bool(released.rowcount)
