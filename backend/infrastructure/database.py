"""Shared database connection configuration; no VPS tables or repository methods."""

import re
from pathlib import Path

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
        match = operation_prefix.match(statement)
        operation = match[1].upper() if match else "QUERY"
        context.platform_trace = span(
            engine.dialect.name + " " + operation,
            attributes={**attributes, "db.operation.name": operation},
        )
        context.platform_trace.__enter__()

    @event.listens_for(engine, "after_cursor_execute")
    def complete(connection, cursor, statement, parameters, context, executemany):
        manager, context.platform_trace = context.platform_trace, None
        manager.__exit__(None, None, None)

    @event.listens_for(engine, "handle_error")
    def error(context):
        manager = getattr(context.execution_context, "platform_trace", None)
        if manager:
            context.execution_context.platform_trace = None
            exc = context.original_exception
            manager.__exit__(type(exc), exc, exc.__traceback__)
