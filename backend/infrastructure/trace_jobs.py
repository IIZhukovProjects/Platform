"""Keep request context with durable jobs across worker processes and retries."""

from contextlib import contextmanager
from time import monotonic, time

from sqlalchemy import Column, Float, String, Table, delete, insert, select

from agent.src.infrastructure.tracing import (
    current_traceparent,
    job_span,
    tracing_active,
)

from .database import metadata

contexts = Table(
    "platform_job_traces",
    metadata,
    Column("job_id", String, primary_key=True),
    Column("traceparent", String(55), nullable=False),
    Column("expires_at", Float, nullable=False, index=True),
)
cleanup_after = 0


def remember(connection, identity):
    parent = current_traceparent()
    if parent:
        connection.execute(
            insert(contexts).values(
                job_id=identity,
                traceparent=parent,
                expires_at=time() + 7 * 86400,
            )
        )


@contextmanager
def consume(engine, name, identity):
    if not tracing_active():
        yield
        return
    global cleanup_after
    try:
        with engine.begin() as connection:
            now = time()
            if monotonic() >= cleanup_after:
                connection.execute(delete(contexts).where(contexts.c.expires_at < now))
                cleanup_after = monotonic() + 300
            parent = connection.scalar(
                select(contexts.c.traceparent).where(
                    contexts.c.job_id == identity, contexts.c.expires_at >= now
                )
            )
    except Exception:
        # Context lookup is optional for successful execution of the job.
        parent = None
    with job_span(name, identity, parent):
        yield
