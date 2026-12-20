"""Persistent control-plane state; PostgreSQL in Compose, SQLite for isolated tests."""

import hashlib
from contextlib import nullcontext
import json
import os
import secrets
import time
from pathlib import Path
from uuid import uuid4
from platform_backend.infrastructure.trace_jobs import remember
from platform_backend.infrastructure.database import connect_database
from platform_backend.infrastructure.encryption import (
    create_cipher,
    encrypt_json,
    decrypt_json,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy import (
    Table,
    Column,
    String,
    Text,
    Float,
    Integer,
    Index,
    and_,
    or_,
    func,
    cast,
    case,
    select,
    update,
    insert,
)

from platform_backend.infrastructure.database import metadata, authority_is_read
from platform_backend.settings import Settings
from platform_backend.infrastructure.execution import checkpoint
from sqlalchemy import event

hosts = Table(
    "control_hosts",
    metadata,
    Column("id", String, primary_key=True),
    Column("name", String, unique=True),
    Column("mesh_ip", String, unique=True),
    Column("status", String),
    Column("public", Text),
    Column("credential", Text),
    Column("observation", Text),
    Column("updated_at", Float),
)
jobs = Table(
    "control_jobs",
    metadata,
    Column("id", String, primary_key=True),
    Column("host_id", String),
    Column("kind", String),
    Column("status", String),
    Column("input", Text),
    Column("result", Text),
    Column("error", Text),
    Column("created_at", Float),
    Column("updated_at", Float),
    Column("lease_until", Float),
    Column("owner", String),
    Column("fence", Integer),
    Column("idempotency", String, unique=True),
    Column("input_hash", String),
    Column("actor_user_id", String),
    Column("actor_session_id", String),
)
Index("ix_control_jobs_host_created", jobs.c.host_id, jobs.c.created_at, jobs.c.id)
Index("ix_control_jobs_status_created", jobs.c.status, jobs.c.created_at, jobs.c.id)
jobs_created_index = Index("ix_control_jobs_created", jobs.c.created_at, jobs.c.id)
settings = Table(
    "control_settings",
    metadata,
    Column("key", String, primary_key=True),
    Column("value", Text),
    Column("revision", Integer, nullable=False, server_default="0"),
)


def identifier(prefix):
    return prefix + "_" + uuid4().hex


def read_only_probe(table, dialect):
    """Only typed inspect jobs can share a host; all other commands stay exclusive.

    A non-null probeId makes transport/relay authorization select an immutable
    inspect grant or reject the job before I/O. It can never select configure.
    """
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import JSONB
        reference = cast(table.c.input, JSONB)["probeId"].astext
    else:
        reference = func.json_extract(table.c.input, "$.probeId")
    return func.coalesce(or_(
        and_(table.c.kind == "internet.transport.dispatch", func.length(reference) == 39,
             reference.startswith("tprobe_", autoescape=True)),
        and_(table.c.kind == "internet.relay.dispatch", func.length(reference) == 39,
             reference.startswith("rprobe_", autoescape=True)),
    ), False)


def different_relay_component(reader, writer, dialect):
    """Prove unrelated immutable relay resources from their registered outboxes.

    This is queue admission only. Every I/O and ACK retains its complete scope
    checks; native instance and owner locks still serialize actual mutations.
    Matching controller/generation/revision keeps the shared native floor fixed.
    """
    from platform_backend.modules.network.relay_delivery import intents, probes
    read_delivery=intents.alias('reading_relay')
    write_delivery=intents.alias('changing_relay')
    inspection=probes.alias('reading_relay_probe')
    if dialect=='postgresql':
        from sqlalchemy.dialects.postgresql import JSONB
        value=cast(reader.c.input,JSONB)
        delivery_id,probe_id=value['deliveryId'].astext,value['probeId'].astext
        write_id=cast(writer.c.input,JSONB)['deliveryId'].astext
        read_revision=cast(read_delivery.c.plan,JSONB)['grant']['revision'].astext
        write_revision=cast(write_delivery.c.plan,JSONB)['grant']['revision'].astext
    else:
        delivery_id=func.json_extract(reader.c.input,'$.deliveryId')
        probe_id=func.json_extract(reader.c.input,'$.probeId')
        write_id=func.json_extract(writer.c.input,'$.deliveryId')
        read_revision=func.json_extract(read_delivery.c.plan,'$.grant.revision')
        write_revision=func.json_extract(write_delivery.c.plan,'$.grant.revision')
    return select(read_delivery.c.id).select_from(read_delivery.join(inspection,
        inspection.c.delivery_id==read_delivery.c.id).join(write_delivery,
        write_delivery.c.id==write_id)).where(
            read_delivery.c.id==delivery_id,inspection.c.id==probe_id,
            inspection.c.job_id==reader.c.id,write_delivery.c.job_id==writer.c.id,
            read_delivery.c.node_id==reader.c.host_id,write_delivery.c.node_id==writer.c.host_id,
            reader.c.host_id==writer.c.host_id,
            read_delivery.c.operation=='configure',write_delivery.c.operation=='configure',
            read_delivery.c.component_id!=write_delivery.c.component_id,
            read_delivery.c.generation==write_delivery.c.generation,
            read_revision==write_revision,
            read_delivery.c.controller==write_delivery.c.controller,
        ).correlate(reader,writer).exists()


def separate_network_change(reader, writer, dialect):
    """Only a typed, unrelated network writer may overlap immutable inspections.

    Node install/upgrade, arbitrary commands and same-resource changes stay
    exclusive. Distinct relay components require registered matching-scope rows.
    Native instance/fence/root locks still order each real operation.
    """
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import JSONB
        value = cast(writer.c.input, JSONB)
        probe, delivery, batch, workload = (value[key].astext for key in ("probeId", "deliveryId", "batchId", "workloadId"))
        requested_node = value["request"]["nodeId"].astext
    else:
        probe, delivery, batch, workload = (func.json_extract(writer.c.input, "$." + key)
                                  for key in ("probeId", "deliveryId", "batchId", "workloadId"))
        requested_node = func.json_extract(writer.c.input, "$.request.nodeId")
    relay_change = and_(writer.c.kind == "internet.relay.dispatch", probe.is_(None),
        func.length(delivery) == 42, delivery.startswith("rdelivery_", autoescape=True))
    transport_change = and_(writer.c.kind == "internet.transport.dispatch", probe.is_(None),
        func.length(batch) == 39, batch.startswith("tbatch_", autoescape=True))
    forward_change = and_(writer.c.kind == "internet.wg-forward.dispatch",
        func.length(delivery) == 43, delivery.startswith("wgdelivery_", autoescape=True))
    wireguard_change = and_(writer.c.kind.in_(("internet.node.apply", "internet.wg-sessions.read")),
        func.length(workload) == 35, workload.startswith("ow_", autoescape=True),
        requested_node == writer.c.host_id)
    return func.coalesce(or_(forward_change, wireguard_change,
        and_(reader.c.kind == "internet.transport.dispatch", relay_change),
        and_(reader.c.kind == "internet.relay.dispatch", transport_change),
        and_(reader.c.kind == "internet.relay.dispatch",relay_change,
             different_relay_component(reader,writer,dialect))), False)


class Store:
    def __init__(self, url=None, key=None, state_dir=None, *, config=None):
        self.config = config or Settings.load()
        self.engine, self.state_dir = connect_database(
            url or self.config.database_url, state_dir or self.config.state_dir
        )
        self.cipher = create_cipher(key or self.config.encryption_key)

        def before_execute(connection, clause, multiparams, params, execution_options):
            if getattr(clause, "is_dml", False):
                checkpoint(connection)

        event.listen(self.engine, "before_execute", before_execute)
        from .schema import initialize

        initialize(self.engine)

    def encrypt(self, value):
        return encrypt_json(self.cipher, value)

    def decrypt(self, value):
        return decrypt_json(self.cipher, value)

    def host(self, ident, *, connection=None):
        from platform_backend.infrastructure.metadata_reads import metadata_read
        with (nullcontext(connection) if connection is not None else self.engine.connect()) as c:
            def read():
                row = c.execute(select(hosts).where(hosts.c.id == ident)).mappings().first()
                return dict(row) if row else None
            return metadata_read(c, ('host', ident), read)

    def list_hosts(self, *, connection=None):
        from platform_backend.infrastructure.metadata_reads import metadata_read
        with (nullcontext(connection) if connection is not None else self.engine.connect()) as c:
            return metadata_read(c, ('hosts',), lambda: [
                dict(r) for r in c.execute(select(hosts).order_by(hosts.c.id)).mappings()])

    def save_host(self, ident, **values):
        with self.engine.begin() as c:
            c.execute(
                update(hosts)
                .where(hosts.c.id == ident)
                .values(updated_at=time.time(), **values)
            )

    def network(self, *, connection=None):
        with (nullcontext(connection) if connection is not None else self.engine.connect()) as c:
            row = (
                c.execute(select(settings).where(settings.c.key == "network"))
                .mappings()
                .first()
            )
        value = self.decrypt(row["value"]) if row else {}
        value["_network_revision"] = row["revision"] if row else 0
        return value

    def save_network(self, value):
        expected = value.get("_network_revision")
        payload = {key: item for key, item in value.items() if not key.startswith("_")}
        with self.engine.begin() as c:
            if self.engine.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
            row = (
                c.execute(select(settings).where(settings.c.key == "network"))
                .mappings()
                .first()
            )
            revision = row["revision"] if row else 0
            if expected is not None and expected != revision:
                raise ValueError(
                    "Network configuration changed concurrently; reconcile before retry"
                )
            if row:
                changed = c.execute(
                    update(settings)
                    .where(settings.c.key == "network", settings.c.revision == revision)
                    .values(value=self.encrypt(payload), revision=revision + 1)
                ).rowcount
                if changed != 1:
                    raise ValueError(
                        "Network configuration changed concurrently; reconcile before retry"
                    )
            else:
                c.execute(
                    insert(settings).values(
                        key="network", value=self.encrypt(payload), revision=1
                    )
                )
        value["_network_revision"] = revision + 1

    def owns_lease(self, job, connection=None):
        from contextlib import nullcontext

        with (
            nullcontext(connection)
            if connection is not None
            else self.engine.connect() as c
        ):
            query = select(jobs.c.id).where(
                jobs.c.id == job["id"],
                jobs.c.owner == job["owner"],
                jobs.c.fence == job["fence"],
                jobs.c.status == "running",
                jobs.c.lease_until >= self.lease_time(c),
            )
            if connection is not None and self.engine.dialect.name == "postgresql":
                query = query.with_for_update()
            return c.execute(query).first() is not None

    def enqueue(self, host_id, kind, payload, idem, connection=None, actor=None):
        from .migration_authority import current_migration
        migration_id = current_migration()
        if "_migrationId" in payload and payload["_migrationId"] != migration_id:
            raise DomainError("forbidden", "Reserved migration job authority")
        if migration_id:
            payload = {**payload, "_migrationId": migration_id}
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode()
        ).hexdigest()
        scope = host_id + ":" + kind + ":" + (actor.user_id + ":" if actor else "") + idem
        from contextlib import nullcontext

        with (
            nullcontext(connection)
            if connection is not None
            else self.engine.begin() as c
        ):
            if connection is None and self.engine.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
            # Appending a queue row does not modify the host. A shared authority
            # scope already freezes its metadata: upgrading SHARE to UPDATE here
            # deadlocks independent probes/forward renewals on their common exit.
            # SHARE still excludes migration admission and host metadata writers;
            # ordinary enqueue retains its existing exclusive admission path.
            if self.engine.dialect.name == "postgresql":
                c.execute(select(hosts.c.id).where(hosts.c.id == host_id)
                    .with_for_update(read=authority_is_read(c))).first()
            previous = (
                c.execute(select(jobs).where(jobs.c.idempotency == scope))
                .mappings()
                .first()
            )
            if previous:
                if previous["input_hash"] != digest:
                    raise ValueError("Idempotency key reused for different input")
                return dict(previous)
            from .migration_authority import require_control_authority
            require_control_authority(c, host_id, kind, payload)
            now = time.time()
            ident = identifier("ctrl_op")
            try:
                with c.begin_nested():
                    c.execute(
                        insert(jobs).values(
                            id=ident,
                            host_id=host_id,
                            kind=kind,
                            status="queued",
                            input=json.dumps(payload),
                            result="{}",
                            error=None,
                            created_at=now,
                            updated_at=now,
                            lease_until=0,
                            owner=None,
                            fence=0,
                            idempotency=scope,
                            input_hash=digest,
                            actor_user_id=actor.user_id if actor else None,
                            actor_session_id=actor.session_id if actor else None,
                        )
                    )
                    remember(c, ident)
            except IntegrityError:
                previous = (
                    c.execute(select(jobs).where(jobs.c.idempotency == scope))
                    .mappings()
                    .one()
                )
                if previous["input_hash"] != digest:
                    raise ValueError("Idempotency key reused for different input")
                return dict(previous)
            return dict(
                c.execute(select(jobs).where(jobs.c.id == ident)).mappings().one()
            )

    def get_job(self, ident):
        with self.engine.connect() as c:
            row = c.execute(select(jobs).where(jobs.c.id == ident)).mappings().first()
        return dict(row) if row else None

    def last_successful_job(self, host_id, kind, idempotency_prefix):
        scope = f"{host_id}:{kind}:{idempotency_prefix}"
        query = select(jobs).where(
            jobs.c.host_id == host_id,
            jobs.c.kind == kind,
            jobs.c.status == "succeeded",
            jobs.c.idempotency.startswith(scope, autoescape=True),
        ).order_by(jobs.c.created_at.desc(), jobs.c.id.desc()).limit(1)
        with self.engine.connect() as connection:
            row = connection.execute(query).mappings().first()
        return dict(row) if row else None

    def has_pending_job(self, host_id, kind):
        with self.engine.connect() as connection:
            return connection.execute(
                select(jobs.c.id)
                .where(
                    jobs.c.host_id == host_id,
                    jobs.c.kind == kind,
                    jobs.c.status.in_(("queued", "running", "cancel_requested")),
                )
                .limit(1)
            ).first() is not None

    def list_jobs(self, host_id=None):
        query = select(jobs).order_by(jobs.c.created_at.desc()).limit(100)
        if host_id:
            query = query.where(jobs.c.host_id == host_id)
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(query).mappings()]

    def lease_time(self, connection):
        if self.engine.dialect.name == "postgresql":
            return float(
                connection.exec_driver_sql(
                    "SELECT extract(epoch from clock_timestamp())"
                ).scalar_one()
            )
        return time.time()

    def claim(self, owner, lane=None):
        # Most polls are negative. Do not acquire the global writer lock or
        # compute host-conflict subqueries until this lane has a due candidate.
        # A positive result is only a hint: the existing locked claim below
        # rechecks every lease, host exclusion and writer/read-probe invariant.
        due = func.extract('epoch', func.clock_timestamp()) if self.engine.dialect.name == 'postgresql' else time.time()
        pending = select(jobs.c.id).where(jobs.c.status.in_(('queued', 'running')),
                                         jobs.c.lease_until < due).limit(1)
        backups = ('observability.journal-backup', 'observability.journal-restore',
                   'observability.journal-prune')
        if lane == 'observe':
            pending = pending.where(jobs.c.kind == 'vps.observe')
        elif lane == 'internet':
            pending = pending.where(jobs.c.kind == 'internet.reconcile')
        elif lane == 'obs-backup':
            pending = pending.where(jobs.c.kind.in_(backups))
        elif lane == 'control':
            pending = pending.where(jobs.c.kind.not_in(('vps.observe', 'internet.reconcile', *backups)))
        elif lane is not None:
            raise ValueError('Unsupported worker lane')
        with self.engine.connect() as c:
            if c.execute(pending).first() is None:
                return None
        with self.engine.begin() as c:
            now = self.lease_time(c)
            if self.engine.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
            query = (
                select(jobs)
                .where(
                    (jobs.c.status == "queued") & (jobs.c.lease_until < now)
                    | (jobs.c.status == "running") & (jobs.c.lease_until < now)
                )
                .order_by(jobs.c.created_at)
                .limit(1)
            )
            if self.engine.dialect.name == "postgresql":
                c.exec_driver_sql("SELECT pg_advisory_xact_lock(721405)")
                query = query.with_for_update(skip_locked=True)
            active = (jobs.c.status == "running") & (jobs.c.lease_until >= now)
            if lane == "observe":
                busy_hosts = select(jobs.c.host_id).where(
                    active, jobs.c.kind == "vps.observe"
                )
                query = query.where(
                    jobs.c.kind == "vps.observe", jobs.c.host_id.not_in(busy_hosts)
                )
            elif lane == "internet":
                query = query.where(jobs.c.kind == "internet.reconcile")
            elif lane in (None, "control", "obs-backup"):
                busy_hosts = (
                    select(jobs.c.host_id).where(active)
                    if lane is None
                    else select(jobs.c.host_id).where(
                        active, jobs.c.kind != "vps.observe", jobs.c.kind != "internet.reconcile"
                    )
                )
                if lane == "control":
                    # The assigned management carrier is needed to dispatch
                    # every other foreign-node operation. Renew it before
                    # queued data work, preserving active-host exclusion below.
                    query=query.order_by(None).order_by(
                        case((jobs.c.kind=='agent.control.apply',0),else_=1),
                        jobs.c.created_at,jobs.c.id)
                    # Bounded immutable inspections may overlap a typed writer for
                    # another network module. Writers remain mutually exclusive;
                    # generic operations and conflicting component changes exclude readers.
                    # Native instance/fence/root locks remain authoritative.
                    busy = jobs.alias("busy_control")
                    busy_active = and_(busy.c.status == "running", busy.c.lease_until >= now,
                        busy.c.kind.not_in(("vps.observe", "internet.reconcile")))
                    probe = read_only_probe(jobs, self.engine.dialect.name)
                    busy_probe = read_only_probe(busy, self.engine.dialect.name)
                    mutations = select(busy.c.host_id).where(busy_active, ~busy_probe,
                        ~separate_network_change(jobs, busy, self.engine.dialect.name)).correlate(jobs)
                    full = select(busy.c.host_id).where(busy_active, busy_probe).group_by(
                        busy.c.host_id).having(func.count() >= self.config.control_inspections_per_host)
                    waiting = jobs.alias("waiting_mutation")
                    older_mutation = select(waiting.c.id).where(
                        waiting.c.host_id == jobs.c.host_id,
                        waiting.c.status.in_(("queued", "running")), waiting.c.lease_until < now,
                        waiting.c.created_at <= jobs.c.created_at,
                        waiting.c.kind.not_in(("vps.observe", "internet.reconcile")),
                        ~read_only_probe(waiting, self.engine.dialect.name),
                        ~separate_network_change(jobs, waiting, self.engine.dialect.name)).correlate(jobs).exists()
                    # Apply the same permitted overlap in both arrival orders.
                    # A writer excludes every other writer and any conflicting
                    # inspection. Unrelated typed inspection resources remain
                    # available; generic and same-module changes stay exclusive.
                    writer_blockers = select(busy.c.host_id).where(busy_active, or_(
                        ~busy_probe,
                        ~separate_network_change(busy, jobs, self.engine.dialect.name))).correlate(jobs)
                    query = query.where(or_(
                        and_(probe, jobs.c.host_id.not_in(mutations), jobs.c.host_id.not_in(full), ~older_mutation),
                        and_(~probe, jobs.c.host_id.not_in(writer_blockers))))
                else:
                    query = query.where(jobs.c.host_id.not_in(busy_hosts))
                backup_kinds = (
                    "observability.journal-backup",
                    "observability.journal-restore",
                    "observability.journal-prune",
                )
                if lane == "control":
                    query = query.where(
                        jobs.c.kind != "vps.observe", jobs.c.kind != "internet.reconcile", jobs.c.kind.not_in(backup_kinds)
                    )
                elif lane == "obs-backup":
                    query = query.where(jobs.c.kind.in_(backup_kinds))
                network_kinds = (
                    "vps.onboard",
                    "vps.enrollment.prepare",
                    "vps.enrollment.confirm",
                    "vps.configure",
                    "network.dns",
                    "network.delivery-dns",
                    "observability.dns",
                    "vps.detach",
                    "agent.upgrade",
                    "agent.re-enroll",
                )
                if c.execute(
                    select(jobs.c.id)
                    .where(active, jobs.c.kind.in_(network_kinds))
                    .limit(1)
                ).first():
                    query = query.where(jobs.c.kind.not_in(network_kinds))
            else:
                raise ValueError("Unsupported worker lane")
            row = c.execute(query).mappings().first()
            if not row:
                return None
            c.execute(
                update(jobs)
                .where(jobs.c.id == row["id"], jobs.c.fence == row["fence"])
                .values(
                    status="running",
                    owner=owner,
                    fence=row["fence"] + 1,
                    lease_until=now + 90,
                    updated_at=now,
                )
            )
            return dict(
                c.execute(select(jobs).where(jobs.c.id == row["id"])).mappings().one()
            )

    def heartbeat(self, job):
        with self.engine.begin() as c:
            now = self.lease_time(c)
            return (
                c.execute(
                    update(jobs)
                    .where(
                        jobs.c.id == job["id"],
                        jobs.c.owner == job["owner"],
                        jobs.c.fence == job["fence"],
                        jobs.c.status == "running",
                        jobs.c.lease_until >= now,
                    )
                    .values(lease_until=now + 90, updated_at=now)
                ).rowcount
                == 1
            )

    def finish(self, job, status, result=None, error=None):
        with self.engine.begin() as c:
            now = self.lease_time(c)
            return (
                c.execute(
                    update(jobs)
                    .where(
                        jobs.c.id == job["id"],
                        jobs.c.owner == job["owner"],
                        jobs.c.fence == job["fence"],
                        jobs.c.status == "running",
                        jobs.c.lease_until >= now,
                    )
                    .values(
                        status=status,
                        result=json.dumps(result or {}),
                        error=error,
                        lease_until=0,
                        updated_at=now,
                    )
                ).rowcount
                == 1
            )

    def retry(self, job, delay, error):
        with self.engine.begin() as c:
            now = self.lease_time(c)
            return (
                c.execute(
                    update(jobs)
                    .where(
                        jobs.c.id == job["id"],
                        jobs.c.owner == job["owner"],
                        jobs.c.fence == job["fence"],
                        jobs.c.status == "running",
                        jobs.c.lease_until >= now,
                    )
                    .values(
                        status="queued",
                        owner=None,
                        lease_until=now + delay,
                        updated_at=now,
                        error=error,
                    )
                ).rowcount
                == 1
            )

    def claim_probe(self):
        from .probes import claim_probe

        return claim_probe(self)

    def finish_probe(self, probe, observation=None, *, error=None):
        from .probes import finish_probe

        return finish_probe(self, probe, observation, error=error)


def initialize(store):
    from .state_repository import initialize as implementation

    return implementation(store)


def ensure_agent(store, host_id):
    from .state_repository import ensure_agent as implementation

    return implementation(store, host_id)


def existing_agent(store, host_id):
    from .state_repository import existing_agent as implementation

    return implementation(store, host_id)


def get_agent(store, host_id):
    from .state_repository import get_agent as implementation

    return implementation(store, host_id)


def set_desired(store, host_id, spec, expected_revision):
    from .state_repository import set_desired as implementation

    return implementation(store, host_id, spec, expected_revision)


def persist_spec(store, host_id, spec, *, expected_generation=None):
    from .state_repository import persist_spec as implementation

    return implementation(store, host_id, spec,expected_generation=expected_generation)


def mark_applied(store, host_id, generation):
    from .state_repository import mark_applied as implementation

    return implementation(store, host_id, generation)


def observe_agent(
    store, host_id, observation, limit=100, connection=None, allow_identity_change=False
):
    from .state_repository import observe_agent as implementation

    return implementation(
        store, host_id, observation, limit, connection, allow_identity_change
    )


def audit(
    store, host_id, action, actor="administrator", operation_id=None, details=None, *, connection=None
):
    from .state_repository import audit as implementation

    return implementation(store, host_id, action, actor, operation_id, details, connection=connection)


def step(store, operation_id, key, status, attempt=1, details=None):
    from .state_repository import step as implementation

    return implementation(store, operation_id, key, status, attempt, details)


def operation_steps(store, operation_id):
    from .state_repository import operation_steps as implementation

    return implementation(store, operation_id)


def agent_record(store, identity):
    from .queries import agent_record as implementation

    return implementation(store, identity)


def agent_records(store):
    from .queries import agent_records as implementation

    return implementation(store)


def latest_config(store, host_id):
    from .queries import latest_config as implementation

    return implementation(store, host_id)


def configuration_records(store, host_id, limit=50):
    from .queries import configuration_records as implementation

    return implementation(store, host_id, limit)


def observation_records(store, host_id, limit=50):
    from .queries import observation_records as implementation

    return implementation(store, host_id, limit)


def audit_records(store, host_id, limit=50):
    from .queries import audit_records as implementation

    return implementation(store, host_id, limit)


def step_records(store, operation_id, limit=None, deterministic=True):
    from .queries import step_records as implementation

    return implementation(store, operation_id, limit, deterministic)


def metric_observations(store, host_id, low, high):
    from .queries import metric_observations as implementation

    return implementation(store, host_id, low, high)


def secret_setting(store, key):
    from .queries import secret_setting as implementation

    return implementation(store, key)


def create_secret_setting(store, key, value):
    from .queries import create_secret_setting as implementation

    return implementation(store, key, value)


def replace_secret_setting(store, key, old, value):
    from .queries import replace_secret_setting as implementation

    return implementation(store, key, old, value)


def find_idempotent_job(store, scope):
    from .queries import find_idempotent_job as implementation

    return implementation(store, scope)


def update_agent(store, host_id, **values):
    from .queries import update_agent as implementation

    return implementation(store, host_id, **values)


def cancel_queued_job(store, identity):
    from .queries import cancel_queued_job as implementation

    return implementation(store, identity)


def patch_host_record(store, identity, expected_public, name, public, fields):
    from .queries import patch_host_record as implementation

    return implementation(store, identity, expected_public, name, public, fields)


def replace_credentials(
    store, identity, expected_public, expected_credential, public, credential
):
    from .queries import replace_credentials as implementation

    return implementation(
        store, identity, expected_public, expected_credential, public, credential
    )


def consume_host_key_challenge(
    store,
    identity,
    challenge_id,
    raw,
    expected_public,
    expected_credential,
    public,
    credential,
):
    from .queries import consume_host_key_challenge as implementation

    return implementation(
        store,
        identity,
        challenge_id,
        raw,
        expected_public,
        expected_credential,
        public,
        credential,
    )


def enqueue_agent_action(store, host_id, action, version, revision, key, *, software_source=None, actor=None):
    from .queries import enqueue_agent_action as implementation

    return implementation(store, host_id, action, version, revision, key,
                          software_source=software_source, actor=actor)


def enqueue_configuration(store, id, payload, if_match, idempotency_key):
    from .queries import enqueue_configuration as implementation

    return implementation(store, id, payload, if_match, idempotency_key)


def operation_page(store, filters, cursor, limit, *, summary=False, principal=None):
    from .queries import operation_page as implementation

    return implementation(store, filters, cursor, limit, summary=summary, principal=principal)


def audit_page(store, filters, cursor, limit):
    from .queries import audit_page as implementation

    return implementation(store, filters, cursor, limit)


def persist_observation_receipt(store, host, job, result):
    from .queries import persist_observation_receipt as implementation

    return implementation(store, host, job, result)


def register_host(store, name, incoming, labels, region, idempotency_key,*,enrollment_mode="automatic",actor=None):
    from .registration import register_host as implementation

    return implementation(store, name, incoming, labels, region, idempotency_key,
                          enrollment_mode=enrollment_mode, **({"actor": actor} if actor is not None else {}))


def last_control_operation_id(store, host_id):
    with store.engine.connect() as connection:
        return connection.execute(
            select(jobs.c.id)
            .where(jobs.c.host_id == host_id, jobs.c.kind != "vps.observe")
            .order_by(jobs.c.created_at.desc(), jobs.c.id.desc())
            .limit(1)
        ).scalar_one_or_none()


host_projects = Table(
    "control_host_projects",
    metadata,
    Column("host_id", String, primary_key=True),
    Column("project_id", String, primary_key=True),
)


def host_project_ids(store, host_id, *, connection=None):
    with (nullcontext(connection) if connection is not None else store.engine.connect()) as c:
        return list(
            c.execute(
                select(host_projects.c.project_id).where(
                    host_projects.c.host_id == host_id
                )
            ).scalars()
        )


def set_host_projects(store, host_id, project_ids):
    from sqlalchemy import delete

    with store.engine.begin() as c:
        c.execute(delete(host_projects).where(host_projects.c.host_id == host_id))
        for project_id in sorted(set(project_ids)):
            c.execute(
                insert(host_projects).values(host_id=host_id, project_id=project_id)
            )


def agent_relay_credentials(store, url):
    from urllib.parse import urlsplit

    parsed = urlsplit(url)
    host = next(
        (
            h
            for h in store.list_hosts()
            if h["mesh_ip"] == parsed.hostname and h["status"] != "detached"
        ),
        None,
    )
    if host is None:
        raise ValueError("No enrolled VPS for private agent endpoint")
    public = json.loads(host["public"])
    configured = urlsplit(public.get("agentUrl") or "")
    if configured.hostname != parsed.hostname or (configured.port or 80) != (
        parsed.port or 80
    ):
        raise ValueError("Endpoint does not match enrolled agent")
    agent = ensure_agent(store, host["id"])
    if agent["status"] == "revoked" or agent["desired_status"] == "revoked":
        raise ValueError("Agent credential has been revoked")
    credentials = store.decrypt(host["credential"])
    credentials["expected_fingerprint"] = public.get(
        "hostKeyFingerprint"
    ) or credentials.get("expected_fingerprint")
    return credentials, store.state_dir


def host_projects_map(store, host_ids):
    from .queries import host_projects_map as implementation
    return implementation(store, host_ids)


def host_read_context(store, host_ids, project_ids=None):
    from .queries import host_read_context as implementation
    return implementation(store, host_ids, project_ids)


def operation_steps_map(store, operation_ids):
    from .queries import operation_steps_map as implementation
    return implementation(store, operation_ids)


def metrics_relay_hosts(store, connection):
    """Existing ICMP management assignments, never inferred network routes."""
    from .control_routes import pools
    return [dict(row) for row in connection.execute(
        select(hosts).join(pools, pools.c.target == hosts.c.id)
        .where(hosts.c.status == 'ready')).mappings()]


def metrics_agent_authority(store, host_id, connection):
    """Read enrollment without creating agents or taking a writer lock."""
    from .state_repository import agents
    from .control_routes import pools
    row = connection.execute(select(agents).where(agents.c.host_id == host_id)).mappings().first()
    revision = connection.scalar(select(pools.c.revision).where(pools.c.target == host_id))
    if (row is None or revision is None or row['status'] == 'revoked'
            or row['desired_status'] == 'revoked' or not row['remote_identity']):
        return None
    return {'identity': row['remote_identity'], 'generation': row['credential_generation'],
            'revision': revision}
