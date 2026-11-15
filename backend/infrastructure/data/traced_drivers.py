"""Native PostgreSQL and Valkey transport spans with bounded names."""

import psycopg
from psycopg import Cursor
from redis import Redis
from redis.client import Pipeline

from agent.src.infrastructure.tracing import span


def postgres_attributes(host, port):
    return {"db.system.name": "postgresql", "server.address": host, "server.port": port}


class PostgresCursor(Cursor):
    def execute(self, query, params=None, **kwargs):
        info = self.connection.info
        with span(
            "postgresql query", attributes=postgres_attributes(info.host, info.port)
        ):
            return super().execute(query, params, **kwargs)


def connect_postgres(**kwargs):
    with span(
        "postgresql connect",
        attributes=postgres_attributes(kwargs["host"], kwargs["port"]),
    ):
        return psycopg.connect(cursor_factory=PostgresCursor, **kwargs)


def valkey_attributes(pool):
    params = pool.connection_kwargs
    values = {"db.system.name": "valkey"}
    if params.get("host"):
        values["server.address"] = params["host"]
    if params.get("port"):
        values["server.port"] = params["port"]
    return values


class TracedPipeline(Pipeline):
    def execute(self, raise_on_error=True):
        with span(
            "valkey pipeline", attributes=valkey_attributes(self.connection_pool)
        ):
            return super().execute(raise_on_error=raise_on_error)


class TracedRedis(Redis):
    def execute_command(self, *args, **kwargs):
        with span("valkey command", attributes=valkey_attributes(self.connection_pool)):
            return super().execute_command(*args, **kwargs)

    def pipeline(self, transaction=True, shard_hint=None):
        return TracedPipeline(
            self.connection_pool,
            self.response_callbacks,
            transaction,
            shard_hint,
        )
