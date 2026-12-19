"""Durable agent identity and immutable desired/observed VPS state."""

from __future__ import annotations
import json
import re
import time
from sqlalchemy import (
    Table,
    Column,
    String,
    Integer,
    Float,
    Text,
    ForeignKey,
    UniqueConstraint,
    Index,
    select,
    insert,
    update,
    delete,
)
from .repository import metadata, hosts, identifier
from .models import AGENT_VERSION
from .projections import sanitize, public_spec
from .operation_errors import failure_message, failure_details

agents = Table(
    "vps_agents",
    metadata,
    Column("id", String, primary_key=True),
    Column("host_id", String, ForeignKey(hosts.c.id), unique=True, nullable=False),
    Column("remote_identity", String),
    Column("desired_version", String, nullable=False),
    Column("observed_version", String),
    Column("status", String, nullable=False),
    Column("desired_status", String, nullable=False, server_default="active"),
    Column("last_seen", Float),
    Column("credential_generation", Integer, nullable=False),
    Column("desired_generation", Integer, nullable=False),
    Column("applied_generation", Integer, nullable=False),
    Column("revision", Integer, nullable=False),
)
configs = Table(
    "vps_config_versions",
    metadata,
    Column("id", String, primary_key=True),
    Column("host_id", String, ForeignKey(hosts.c.id)),
    Column("generation", Integer, nullable=False),
    Column("public_spec", Text, nullable=False),
    Column("encrypted_spec", Text, nullable=False),
    Column("created_at", Float, nullable=False),
    UniqueConstraint("host_id", "generation", name="uq_vps_config_generation"),
)
observations = Table(
    "vps_observations",
    metadata,
    Column("id", String, primary_key=True),
    Column("host_id", String, ForeignKey(hosts.c.id)),
    Column("received_at", Float, nullable=False),
    Column("payload", Text, nullable=False),
)
audit_events = Table(
    "vps_audit_events",
    metadata,
    Column("id", String, primary_key=True),
    Column("host_id", String),
    Column("action", String),
    Column("actor", String),
    Column("operation_id", String),
    Column("created_at", Float),
    Column("details", Text),
)
step_events = Table(
    "vps_operation_steps",
    metadata,
    Column("id", String, primary_key=True),
    Column("operation_id", String, nullable=False),
    Column("step_key", String),
    Column("attempt", Integer),
    Column("status", String),
    Column("created_at", Float),
    Column("details", Text),
)
Index(
    "ix_vps_observations_host_received",
    observations.c.host_id,
    observations.c.received_at,
    observations.c.id,
)
Index(
    "ix_vps_audit_host_created",
    audit_events.c.host_id,
    audit_events.c.created_at,
    audit_events.c.id,
)
Index(
    "ix_vps_steps_operation_created",
    step_events.c.operation_id,
    step_events.c.created_at,
    step_events.c.id,
)


def initialize(store):
    from .schema import initialize as migrate

    migrate(store.engine)


def ensure_agent(store, host_id):
    with store.engine.begin() as c:
        if store.engine.dialect.name == "sqlite":
            c.exec_driver_sql("BEGIN IMMEDIATE")
        row = (
            c.execute(
                select(agents).where(agents.c.host_id == host_id).with_for_update()
            )
            .mappings()
            .first()
        )
        if not row:
            if not c.execute(select(hosts.c.id).where(hosts.c.id == host_id)).first():
                raise KeyError("Unknown VPS")
            c.execute(
                select(hosts.c.id).where(hosts.c.id == host_id).with_for_update()
            ).first()
            row = (
                c.execute(select(agents).where(agents.c.host_id == host_id))
                .mappings()
                .first()
            )
        if not row:
            c.execute(
                insert(agents).values(
                    id=identifier("agent"),
                    host_id=host_id,
                    remote_identity=None,
                    desired_version=AGENT_VERSION,
                    observed_version=None,
                    status="unknown",
                    desired_status="active",
                    last_seen=None,
                    credential_generation=1,
                    desired_generation=0,
                    applied_generation=0,
                    revision=1,
                )
            )
            row = (
                c.execute(select(agents).where(agents.c.host_id == host_id))
                .mappings()
                .one()
            )
        return dict(row)


def existing_agent(store, host_id):
    """Read enrollment without creating a row or acquiring a writer lock.

    This is only a startup preflight. Typed dispatchers must still validate
    current enrollment and all authority under their ordered transaction locks.
    """
    with store.engine.connect() as c:
        row = c.execute(select(agents).where(agents.c.host_id == host_id)).mappings().first()
        return dict(row) if row is not None else None


def get_agent(store, host_id):
    return ensure_agent(store, host_id)


def set_desired(store, host_id, spec, expected_revision):
    ensure_agent(store, host_id)
    with store.engine.begin() as c:
        if store.engine.dialect.name == "sqlite":
            c.exec_driver_sql("BEGIN IMMEDIATE")
        from .migration_authority import require_host_metadata_authority
        require_host_metadata_authority(c, host_id)
        row = (
            c.execute(
                select(agents).where(agents.c.host_id == host_id).with_for_update()
            )
            .mappings()
            .one()
        )
        if row["revision"] != expected_revision:
            raise ValueError("Agent revision mismatch")
        generation = row["desired_generation"] + 1
        spec = json.loads(json.dumps(spec))
        spec["generation"] = generation
        identity = identifier("vcfg")
        c.execute(
            insert(configs).values(
                id=identity,
                host_id=host_id,
                generation=generation,
                public_spec=json.dumps(public_spec(spec)),
                encrypted_spec=store.encrypt(spec),
                created_at=time.time(),
            )
        )
        c.execute(
            update(agents)
            .where(agents.c.host_id == host_id)
            .values(desired_generation=generation, revision=row["revision"] + 1)
        )
        return {
            "id": identity,
            "hostId": host_id,
            "generation": generation,
            "spec": public_spec(spec),
        }


def persist_spec(store, host_id, spec, *, expected_generation=None):
    """Persist a full secret-bearing desired spec once; retries reuse its generation."""
    if expected_generation is not None and (type(expected_generation) is not int or expected_generation<0):
        raise ValueError('Invalid expected configuration generation')
    ensure_agent(store, host_id)
    candidate = json.loads(json.dumps(spec))
    if candidate.get("hostId", host_id) != host_id:
        raise ValueError("Configuration targets another VPS")
    candidate["hostId"] = host_id
    content = {k: v for k, v in candidate.items() if k != "generation"}
    with store.engine.begin() as c:
        if store.engine.dialect.name == "sqlite":
            c.exec_driver_sql("BEGIN IMMEDIATE")
        from .migration_authority import require_host_metadata_authority
        require_host_metadata_authority(c, host_id)
        if expected_generation is not None:
            # Same lock order as enrollment confirmation. Do not turn an initial
            # preparation into an update of a host confirmed during dispatch.
            host_status=c.execute(select(hosts.c.status).where(hosts.c.id==host_id).with_for_update()).scalar_one()
            if host_status in ('ready','detached'):
                raise ValueError('Initial settings require an unconfirmed host')
        row = (
            c.execute(
                select(agents).where(agents.c.host_id == host_id).with_for_update()
            )
            .mappings()
            .one()
        )
        if expected_generation is not None and (row['applied_generation'] or row['remote_identity']
                or row['status']=='revoked' or row['desired_status']=='revoked'):
            raise ValueError('Initial settings require an unconfirmed active agent')
        previous = (
            c.execute(
                select(configs)
                .where(configs.c.host_id == host_id)
                .order_by(configs.c.generation.desc())
                .limit(1)
            )
            .mappings()
            .first()
        )
        if previous:
            saved = store.decrypt(previous["encrypted_spec"])
            if {k: v for k, v in saved.items() if k != "generation"} == content:
                return saved
        if expected_generation is not None and row['desired_generation']!=expected_generation:
            raise ValueError('Desired configuration generation changed; prepare again')
        generation = row["desired_generation"] + 1
        candidate["generation"] = generation
        c.execute(
            insert(configs).values(
                id=identifier("vcfg"),
                host_id=host_id,
                generation=generation,
                public_spec=json.dumps(public_spec(candidate)),
                encrypted_spec=store.encrypt(candidate),
                created_at=time.time(),
            )
        )
        c.execute(
            update(agents)
            .where(agents.c.host_id == host_id)
            .values(desired_generation=generation, revision=row["revision"] + 1)
        )
        return candidate


def mark_applied(store, host_id, generation):
    with store.engine.begin() as c:
        row = (
            c.execute(select(agents).where(agents.c.host_id == host_id))
            .mappings()
            .one()
        )
        if not 0 <= generation <= row["desired_generation"]:
            raise ValueError("Unknown configuration generation")
        if generation < row["applied_generation"]:
            raise ValueError("Cannot move applied generation backwards")
        c.execute(
            update(agents)
            .where(
                agents.c.host_id == host_id, agents.c.applied_generation <= generation
            )
            .values(applied_generation=generation)
        )


def observe_agent(
    store, host_id, observation, limit=100, connection=None, allow_identity_change=False
):
    if connection is None:
        ensure_agent(store, host_id)
    agent = observation.get("agent", observation)
    now = time.time()
    from contextlib import nullcontext

    with (
        nullcontext(connection) if connection is not None else store.engine.begin() as c
    ):
        current = (
            c.execute(
                select(agents).where(agents.c.host_id == host_id).with_for_update()
            )
            .mappings()
            .one()
        )
        remote_id = agent.get("identity", agent.get("id"))
        if (
            not allow_identity_change
            and current["remote_identity"]
            and remote_id
            and (current["remote_identity"] != remote_id)
        ):
            raise ValueError("Agent identity changed; explicit re-enrollment required")
        status = "revoked" if current["status"] == "revoked" else "ready"
        configuration = observation.get("configuration")
        if status != "revoked":
            if configuration and (
                configuration.get("drift") == "detected"
                or configuration.get("phase") in ("failed", "restart_required")
            ):
                status = "needs_attention"
            elif configuration is None and current["status"] == "needs_attention":
                status = "needs_attention"
        observed_generation = agent.get("configGeneration")
        applied = current["applied_generation"]
        if observed_generation is not None:
            if (
                type(observed_generation) is not int
                or observed_generation < applied
                or observed_generation > current["desired_generation"]
            ):
                status = (
                    "revoked" if current["status"] == "revoked" else "needs_attention"
                )
            else:
                applied = observed_generation
        c.execute(
            update(agents)
            .where(agents.c.host_id == host_id)
            .values(
                remote_identity=remote_id or current["remote_identity"],
                observed_version=agent.get("version", current["observed_version"]),
                last_seen=now,
                status=status,
                applied_generation=applied,
                credential_generation=max(
                    current["credential_generation"],
                    int(
                        agent.get(
                            "credentialGeneration", current["credential_generation"]
                        )
                    ),
                ),
            )
        )
        c.execute(
            insert(observations).values(
                id=identifier("obs"),
                host_id=host_id,
                received_at=now,
                payload=json.dumps(sanitize(observation)),
            )
        )
        retained = (
            select(observations.c.id)
            .where(observations.c.host_id == host_id)
            .order_by(observations.c.received_at.desc(), observations.c.id)
            .limit(max(1, min(limit, 1000)))
        )
        c.execute(
            delete(observations).where(
                observations.c.host_id == host_id, observations.c.id.not_in(retained)
            )
        )


def audit(
    store, host_id, action, actor="administrator", operation_id=None, details=None, *, connection=None
):
    from contextlib import nullcontext

    with (nullcontext(connection) if connection is not None else store.engine.begin()) as c:
        c.execute(
            insert(audit_events).values(
                id=identifier("audit"),
                host_id=host_id,
                action=action,
                actor=actor,
                operation_id=operation_id,
                created_at=time.time(),
                details=json.dumps(sanitize(details or {})),
            )
        )


def step(store, operation_id, key, status, attempt=1, details=None):
    with store.engine.begin() as c:
        c.execute(
            insert(step_events).values(
                id=identifier("step"),
                operation_id=operation_id,
                step_key=key,
                attempt=attempt,
                status=status,
                created_at=time.time(),
                details=json.dumps(sanitize(details or {})),
            )
        )


def operation_steps(store, operation_id):
    """Collapse the durable event journal into the latest state of each step attempt."""
    with store.engine.connect() as connection:
        events = (
            connection.execute(
                select(step_events)
                .where(step_events.c.operation_id == operation_id)
                .order_by(step_events.c.created_at, step_events.c.id)
            )
            .mappings()
            .all()
        )
    return collapse_steps(events)


def collapse_steps(events):
    """Project immutable journal events; callers may batch-load many operations."""
    from datetime import datetime, timezone

    def stamp(value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")

    grouped = {}
    for event in events:
        key = (event["step_key"], event["attempt"])
        value = grouped.setdefault(
            key,
            {
                "id": event["id"],
                "key": event["step_key"],
                "name": event["step_key"],
                "status": event["status"],
                "attempt": event["attempt"],
                "startedAt": None,
                "finishedAt": None,
                "durationMs": None,
                "error": None,
            },
        )
        value["status"] = event["status"]
        if event["status"] == "running" and value["startedAt"] is None:
            value["startedAt"] = stamp(event["created_at"])
        if event["status"] not in ("running", "queued"):
            value["finishedAt"] = stamp(event["created_at"])
        details = json.loads(event["details"])
        if details.get("code"):
            value["error"] = {
                "code": details["code"],
                "message": failure_message(
                    details["code"], {"operationError": details}
                ),
                "retryable": False,
                "details": failure_details({"operationError": details}),
            }
    return list(grouped.values())
