"""Shared configuration, trusted locations and sticky sessions; no raw secrets."""
import json
import hashlib
import ipaddress
from uuid import uuid4
from contextlib import contextmanager

from sqlalchemy import Column, Float, Integer, String, Table, Text, UniqueConstraint, insert, select, update, text
from platform_backend.infrastructure.metadata_reads import metadata_read, metadata_reads
from platform_backend.infrastructure.database import metadata, authority_transaction, authority_advisory_lock, authority_read_scope
from .egress_contracts import FIXED_TRANSPORT_PORTS


configuration = Table("internet_configuration", metadata,
    Column("id", String, primary_key=True), Column("revision", Integer, nullable=False),
    Column("payload", Text, nullable=False))
observations = Table("internet_observations", metadata,
    Column("id", String, primary_key=True), Column("payload", Text, nullable=False))
sessions = Table("internet_route_sessions", metadata,
    Column("id", String, primary_key=True),
    Column("subject", String, nullable=False, index=True),
    Column("binding", String, nullable=False, index=True),
    Column("affinity", String, nullable=False, index=True),
    Column("exit_id", String, nullable=False), Column("proxy_id", String, nullable=False),
    Column("valid_until", Float, nullable=False, index=True))
locations = Table("internet_workload_locations", metadata,
    Column("id", String, primary_key=True),
    Column("instance_id", String, nullable=False, unique=True),
    Column("host_id", String, nullable=False), Column("release_id", String, nullable=False))
retirements = Table("internet_retirements", metadata,
    Column("id", String, primary_key=True), Column("revision", Integer, nullable=False),
    Column("generation", Integer, nullable=False), Column("status", String, nullable=False),
    Column("acknowledged_revision", Integer))
transport_space = Table("internet_transport_space", metadata,
    Column("id", String, primary_key=True), Column("payload", Text, nullable=False))
transport_links = Table("internet_transport_links", metadata,
    Column("id", String, primary_key=True), Column("gateway", String, nullable=False),
    Column("exit_id", String, nullable=False), Column("slot", Integer, unique=True, nullable=False),
    Column("table_id", Integer, nullable=False), Column("incarnation", Integer, nullable=False),
    Column("active", Integer, nullable=False), Column("revision", Integer, nullable=False),
    UniqueConstraint("gateway", "exit_id"), UniqueConstraint("gateway", "table_id"))
node_dispatches = Table("internet_node_dispatches", metadata,
    Column("id", String, primary_key=True), Column("payload", Text, nullable=False))
TABLES = [node_dispatches, configuration, observations, sessions, locations, retirements, transport_space, transport_links]


class Records:
    def __init__(self, connection):
        self.connection = connection

    def reconcile_allocations(self, links, space, revision):
        links = {(link.source_vps_id, link.exit_vps_id) for link in links}
        if links and space is None:
            raise ValueError("Explicit transport address space is required")
        encoded = json.dumps(space, sort_keys=True) if space else None
        old_space = self.connection.scalar(select(transport_space.c.payload).where(transport_space.c.id == "active"))
        if old_space and encoded is None and not links:
            # Emergency retirement must not require retaining an unused config
            # field; allocated resources remain reserved for cleanup/audit.
            encoded, space = old_space, json.loads(old_space)
        if old_space and encoded != old_space:
            raise ValueError("Transport address space change requires an explicit migration")
        if not old_space and space:
            self.connection.execute(insert(transport_space).values(id="active", payload=encoded))
        rows = [dict(row) for row in self.connection.execute(select(transport_links)).mappings()]
        existing = {(row["gateway"], row["exit_id"]): row for row in rows}
        for pair, row in existing.items():
            if pair not in links and row["active"]:
                self.connection.execute(update(transport_links).where(transport_links.c.id == row["id"]).values(active=0, revision=revision))
        next_slot = max((row["slot"] for row in rows), default=-1) + 1
        capacity = ipaddress.ip_network(space["ipv4Network"]).num_addresses // 4 if space else 0
        for gateway, exit_id in sorted(links):
            old = existing.get((gateway, exit_id))
            if old:
                if not old["active"]:
                    self.connection.execute(update(transport_links).where(transport_links.c.id == old["id"]).values(
                        active=1, revision=revision, incarnation=old["incarnation"]+1))
                continue
            # Skip unallocated slots only; existing IP/TUN/port ownership never moves.
            while next_slot < capacity and space["firstLocalPort"]+next_slot in FIXED_TRANSPORT_PORTS:
                next_slot += 1
            table_id = max((row["table_id"] for row in rows if row["gateway"] == gateway), default=39999) + 1
            if next_slot >= capacity or table_id > 49999:
                raise ValueError("Transport allocation capacity is exhausted")
            row = dict(id="link_"+uuid4().hex, gateway=gateway, exit_id=exit_id, slot=next_slot,
                       table_id=table_id, incarnation=1, active=1, revision=revision)
            self.connection.execute(insert(transport_links).values(**row))
            rows.append(row)
            next_slot += 1

    def allocations(self):
        return metadata_read(self.connection, ('network.allocations',), self._allocations)

    def _allocations(self):
        value = self.connection.scalar(select(transport_space.c.payload).where(transport_space.c.id == "active"))
        if value is None:
            return []
        space = json.loads(value)
        v4, v6 = [ipaddress.ip_network(space[name]) for name in ("ipv4Network", "ipv6Network")]
        result = []
        for row in self.connection.execute(select(transport_links).order_by(transport_links.c.slot)).mappings():
            offset = 4*row["slot"]
            result.append(dict(id=row["id"], gatewayVpsId=row["gateway"], exitVpsId=row["exit_id"],
                incarnation=row["incarnation"], active=bool(row["active"]), revision=row["revision"],
                entryTunnel=space["firstTunnel"]+2*row["slot"], exitTunnel=space["firstTunnel"]+2*row["slot"]+1,
                entryAddress4=str(v4[offset+1]), exitAddress4=str(v4[offset+2]),
                entryAddress6=str(v6[offset+1]), exitAddress6=str(v6[offset+2]),
                localSshPort=space["firstLocalPort"]+row["slot"], routeTable=row["table_id"]))
        return result

    def dispatch(self, job_id):
        value = self.connection.scalar(select(node_dispatches.c.payload).where(node_dispatches.c.id == job_id))
        return json.loads(value) if value else None

    def save_dispatch(self, job_id, payload):
        self.connection.execute(insert(node_dispatches).values(id=job_id, payload=json.dumps(payload)))

    def config(self):
        return metadata_read(self.connection, ('network.configuration',), self._config)

    def _config(self):
        row = self.connection.execute(select(configuration).where(configuration.c.id == "active")).mappings().first()
        return (row["revision"], json.loads(row["payload"])) if row else (0, None)

    def save_config(self, revision, payload, new=False):
        stmt = insert(configuration) if new else update(configuration).where(configuration.c.id == "active")
        self.connection.execute(stmt.values(id="active", revision=revision, payload=json.dumps(payload)))

    def pending_retirements(self):
        return set(self.connection.scalars(select(retirements.c.id).where(retirements.c.status == "pending")))

    def retire(self, ident, revision, generation):
        exists = self.connection.scalar(select(retirements.c.id).where(retirements.c.id == ident))
        stmt = update(retirements).where(retirements.c.id == ident) if exists else insert(retirements)
        self.connection.execute(stmt.values(id=ident, revision=revision, generation=generation,
                                           status="pending", acknowledged_revision=None))

    def reactivate(self, identifiers):
        if identifiers:
            self.connection.execute(update(retirements).where(retirements.c.id.in_(identifiers))
                                    .values(status="reactivated"))

    def acknowledge_retirement(self, ident, revision):
        self.connection.execute(update(retirements).where(retirements.c.id == ident,
            retirements.c.status == "pending", retirements.c.revision <= revision)
            .values(status="acknowledged", acknowledged_revision=revision))

    def nodes(self):
        return [json.loads(value) for value in self.connection.scalars(select(observations.c.payload))]

    def save_node(self, node):
        exists = self.connection.scalar(select(observations.c.id).where(observations.c.id == node["vpsId"]))
        stmt = update(observations).where(observations.c.id == exists) if exists else insert(observations)
        self.connection.execute(stmt.values(id=node["vpsId"], payload=json.dumps(node)))

    def inactive_subjects(self):
        # Left join retains deleted identities: previously issued grants must
        # remain revocable even after credential cleanup.
        from platform_backend.modules.observability.repository import workload_identities
        from platform_backend.modules.vps.repository import hosts
        rows = self.connection.execute(select(locations.c.id).select_from(
            locations.outerjoin(workload_identities, locations.c.id == workload_identities.c.id)
            .outerjoin(hosts, locations.c.host_id == hosts.c.id)).where(
                (workload_identities.c.id.is_(None)) | (workload_identities.c.revoked != 0)
                | hosts.c.id.is_(None) | (hosts.c.status == "detached")))
        return sorted(rows.scalars())

    def location(self, credential_id):
        row = self.connection.execute(select(locations).where(locations.c.id == credential_id)).mappings().first()
        return dict(row) if row else None

    def bind_location(self, credential_id, instance, host, release):
        self.connection.execute(insert(locations).values(
            id=credential_id, instance_id=instance, host_id=host, release_id=release))

    def session(self, ident, *, lock=False):
        query=select(sessions).where(sessions.c.id == ident)
        if lock:query=query.with_for_update(read=True)
        row = self.connection.execute(query).mappings().first()
        return dict(row) if row else None

    def affinity_session(self, subject, binding, affinity, now):
        row = self.connection.execute(select(sessions).where(
            sessions.c.subject == subject, sessions.c.binding == binding,
            sessions.c.affinity == affinity, sessions.c.valid_until > now
        ).order_by(sessions.c.id).limit(1)).mappings().first()
        return dict(row) if row else None

    def lock_route_session(self, subject, binding, affinity):
        """One logical affinity serializes creation and explicit-ID updates.

        Use a reserved high-bit bigint namespace, separate from the small
        authority keys. A rare digest collision only serializes two sessions.
        SQLite already serializes writes with BEGIN IMMEDIATE.
        """
        if self.connection.dialect.name == 'postgresql':
            value=json.dumps(['internet-route-session-v1',subject,binding,affinity],separators=(',',':'))
            key=(1<<62)|(int.from_bytes(hashlib.sha256(value.encode()).digest()[:8],'big')&((1<<62)-1))
            self.connection.execute(text('SELECT pg_advisory_xact_lock(:key)'),{'key':key})

    def save_session(self, value, new=False):
        stmt = insert(sessions) if new else update(sessions).where(sessions.c.id == value["id"])
        self.connection.execute(stmt.values(**value))


class EgressRepository:
    def __init__(self, engine):
        self.engine = engine

    @contextmanager
    def read_snapshot(self):
        """Consistent operator metadata, without taking the grant writer lock."""
        with self.engine.connect() as connection:
            if self.engine.dialect.name == "postgresql":
                connection = connection.execution_options(isolation_level="REPEATABLE READ")
            with connection.begin():
                if self.engine.dialect.name == "postgresql":
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                elif self.engine.dialect.name == "sqlite":
                    # sqlite3's legacy mode otherwise does not BEGIN on SELECT.
                    connection.exec_driver_sql("BEGIN")
                with metadata_reads(connection, snapshot=True):
                    yield Records(connection)

    @contextmanager
    def transaction(self, *, read_authority=False):
        with authority_transaction(self.engine, read_authority=read_authority) as connection:
            authority_advisory_lock(connection, 721430)
            authority_advisory_lock(connection, 721411)
            if self.engine.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            yield Records(connection)

    @contextmanager
    def discovery_transaction(self, *, session_scope=None, read_authority=False):
        """Commit session-only writes while sharing frozen routing authority.

        Private key reveal/audit runs outside this scope. Match observation
        publishers' NET -> SECRET -> OBS order; otherwise a queued secret
        writer and an observation writer can invert shared lock acquisition.
        The final signing-only phase uses rollback-only read_authority=True.
        """
        if not read_authority and session_scope is None:
            raise ValueError('Session-writing discovery needs its logical scope')
        with authority_transaction(self.engine,read_authority=read_authority) as connection:
            if self.engine.dialect.name=='sqlite':connection.exec_driver_sql('BEGIN IMMEDIATE')
            records=Records(connection)
            # Queued clients must not freeze authority or negative reports while
            # waiting for a hot affinity. Revalidate this optimistic scope after
            # acquiring the actual authority snapshot in the service.
            if session_scope is not None:records.lock_route_session(*session_scope)
            with authority_read_scope(connection,True):
                for key in (721430,721411,721471):authority_advisory_lock(connection,key)
                with metadata_reads(connection):
                    yield records

    @contextmanager
    def observation_transaction(self):
        """Serialize reports without excluding unrelated authority readers.

        Reports update evidence only. Freeze configuration/catalog mutations
        with shared authority locks, then serialize report floors under their
        own writer lock. Commit the evidence; this is not a read rollback scope.
        """
        with self.engine.begin() as connection:
            if self.engine.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            with authority_read_scope(connection, True):
                authority_advisory_lock(connection, 721430)
                authority_advisory_lock(connection, 721411)
                if self.engine.dialect.name == "postgresql":
                    connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721471)")
                yield Records(connection)
