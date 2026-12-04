"""Shared database connection configuration; no VPS tables or repository methods."""

import re
import weakref
from contextlib import contextmanager
from pathlib import Path

from opentelemetry.trace import get_current_span
from sqlalchemy import MetaData, create_engine, event

from agent.src.infrastructure.tracing import span

metadata = MetaData()
operation_prefix = re.compile(
    r"^\s*(SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|WITH|PRAGMA|EXPLAIN)\b", re.I
)


def connect_database(url=None, state_dir=None):
    directory = Path(state_dir or ".local/platform")
    directory.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        url or "sqlite:///" + str(directory / "control.db"),
        pool_pre_ping=True,
    )
    _instrument_engine(engine)
    return engine, directory


def _instrument_engine(engine):
    attributes = {"db.system.name": engine.dialect.name}
    if engine.url.host:
        attributes["server.address"] = engine.url.host
    if engine.url.port:
        attributes["server.port"] = engine.url.port

    @event.listens_for(engine, "before_cursor_execute")
    def before(connection, cursor, statement, parameters, context, executemany):
        if not get_current_span().get_span_context().trace_flags.sampled:
            return
        destination = dict(attributes)
        peer = getattr(getattr(cursor, "connection", None), "info", None)
        if engine.dialect.name == "postgresql" and peer is not None:
            # With libpq failover hosts in URL query parameters, URL.host is empty.
            destination.update({"server.address": peer.host, "server.port": peer.port})
        match = operation_prefix.match(statement)
        operation = match[1].upper() if match else "QUERY"
        context.platform_trace = span(
            engine.dialect.name + " " + operation,
            attributes={**destination, "db.operation.name": operation},
        )
        context.platform_trace.__enter__()

    @event.listens_for(engine, "after_cursor_execute")
    def complete(connection, cursor, statement, parameters, context, executemany):
        manager = getattr(context, "platform_trace", None)
        if manager:
            context.platform_trace = None
            manager.__exit__(None, None, None)

    @event.listens_for(engine, "handle_error")
    def error(context):
        manager = getattr(context.execution_context, "platform_trace", None)
        if manager:
            context.execution_context.platform_trace = None
            exc = context.original_exception
            manager.__exit__(type(exc), exc, exc.__traceback__)


_AUTHORITY_READ = "platform_authority_read"


def authority_is_read(connection):
    """Authorization checks share locks only in explicitly selected scopes.

    Pure reads roll back; a network receipt scope separately locks its one write
    target and commits the ACK without mutating the checked authority records.
    """
    return connection.info.get(_AUTHORITY_READ) is True


@contextmanager
def authority_read_scope(connection, enabled=False):
    # Connection.info survives pool checkout; restore even after an exception.
    missing = object()
    previous = connection.info.get(_AUTHORITY_READ, missing)
    connection.info[_AUTHORITY_READ] = enabled is True
    try:
        yield
    finally:
        if previous is missing:
            connection.info.pop(_AUTHORITY_READ, None)
        else:
            connection.info[_AUTHORITY_READ] = previous


@contextmanager
def authority_transaction(engine, *, read_authority=False):
    """Keep authorization locks until completion without committing pure reads.

    PostgreSQL FOR SHARE takes row locks even in a non-mutating authority read.
    Committing those transactions can wait for WAL durability while retaining
    all authority locks. A rollback releases the same locks after the complete
    check, without requiring durability for a result which changed no records.
    Mutations, private delivery/audit and ACKs retain the default commit path.
    """
    with engine.connect() as connection:
        with connection.begin() as current:
            with authority_read_scope(connection, read_authority):
                yield connection
            if read_authority is True:
                current.rollback()


_INVENTORY_PROJECTION = "platform_inventory_projection"
_INVENTORY_PROJECTION_TOKEN = object()


def inventory_projection_active(connection):
    return connection.info.get(_INVENTORY_PROJECTION) is _INVENTORY_PROJECTION_TOKEN


@contextmanager
def inventory_projection(engine):
    """Consistent PostgreSQL metadata hints, never a permission-issuing scope.

    Callers must authorize before/after this separate snapshot. It cannot write,
    read private secret versions or acquire advisory/row locks. Normal authority
    paths and their compiled statements remain unchanged after pool recheckout.
    This is for trusted metadata builders, not externally supplied SQL.
    """
    from sqlalchemy.sql import visitors
    if engine.dialect.name != "postgresql":
        raise ValueError("PostgreSQL metadata projection required")
    def clone_read(node):
        lock = getattr(node, "_for_update_arg", None)
        if lock is not None:
            if not lock.read:
                raise ValueError("Inventory projection cannot request a writer lock")
            # SQLAlchemy Select uses this generative field for FOR SHARE/KEY
            # SHARE. cloned_traverse copies every Select before changing it;
            # never mutate the original or its normal compiled-cache identity.
            node._for_update_arg = None
    def readonly_statement(connection, statement, multiparams, params, options):
        for node in visitors.iterate(statement):
            if getattr(node, "is_dml", False):
                raise ValueError("Inventory projection cannot write")
            if getattr(node, "name", None) == "managed_secret_versions":
                raise ValueError("Inventory projection cannot read private values")
        return visitors.cloned_traverse(statement, {}, {"select": clone_read}), multiparams, params
    def readonly_sql(connection, cursor, statement, parameters, context, many):
        lowered = statement.lower()
        if (not re.match(r"\s*(SELECT|WITH|SHOW)\b", statement, re.I)
                or re.search(r"\bpg_(?:try_)?advisory", lowered)
                or re.search(r"\bfor\s+(?:no\s+key\s+update|key\s+share|update|share)\b", lowered)
                or "managed_secret_versions" in lowered):
            raise ValueError("Inventory projection accepts only unlocked public reads")
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
        with connection.begin() as current:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            previous = connection.info.get(_INVENTORY_PROJECTION)
            connection.info[_INVENTORY_PROJECTION] = _INVENTORY_PROJECTION_TOKEN
            with authority_read_scope(connection, True):
                event.listen(connection, "before_execute", readonly_statement, retval=True)
                event.listen(connection, "before_cursor_execute", readonly_sql)
                try:
                    yield connection
                finally:
                    event.remove(connection, "before_execute", readonly_statement)
                    event.remove(connection, "before_cursor_execute", readonly_sql)
                    if previous is None:
                        connection.info.pop(_INVENTORY_PROJECTION, None)
                    else:
                        connection.info[_INVENTORY_PROJECTION] = previous
                    current.rollback()


def authority_advisory_lock(connection, key):
    if type(key) is not int or not 0 < key < 2**63:
        raise ValueError("An exact positive advisory authority key is required")
    if inventory_projection_active(connection):
        if not authority_is_read(connection):
            raise ValueError("Inventory projection cannot enter writer authority")
        return
    if connection.dialect.name == "postgresql":
        exclusive = not authority_is_read(connection)
        # A transaction-level lock is already held until this root transaction
        # ends. Re-requesting it adds a DB roundtrip but no authority. Retain only
        # a weak root reference: Connection.info survives pool recheckout.
        # Savepoint acquisitions/upgrades are deliberately uncached, since a
        # rollback can release them while the root transaction remains active.
        root = connection.get_transaction() if hasattr(connection, "get_transaction") else None
        nested = connection.get_nested_transaction() if hasattr(connection, "get_nested_transaction") else None
        cached = connection.info.get("platform_authority_locks")
        if (root is not None and root.is_active and nested is None and cached
                and cached[0]() is root and key in cached[1]
                and (cached[1][key] or not exclusive)):
            return
        function = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
        connection.exec_driver_sql("SELECT " + function + "(" + str(key) + ")")
        # The first SQL statement may have started the transaction implicitly.
        root = connection.get_transaction() if hasattr(connection, "get_transaction") else None
        if root is not None and root.is_active and nested is None:
            if not cached or cached[0]() is not root:
                cached = (weakref.ref(root), {})
                connection.info["platform_authority_locks"] = cached
            cached[1][key] = cached[1].get(key, False) or exclusive
