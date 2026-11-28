"""Agent terminal WebSocket transport."""
from urllib.parse import urlsplit, urlunsplit
from contextlib import asynccontextmanager

from agent.src.infrastructure.tracing import current_traceparent, span


@asynccontextmanager
async def upstream_connect(uri, token):
    import websockets

    parsed = urlsplit(uri)
    with span("agent websocket", attributes={"server.address": parsed.hostname, "server.port": parsed.port}):
        headers = {"Authorization": "Bearer " + token}
        if parent := current_traceparent():
            headers["traceparent"] = parent
        async with websockets.connect(
            uri,
            additional_headers=headers,
            max_size=16384,
            open_timeout=5,
            close_timeout=2,
            ping_interval=20,
        ) as connection:
            yield connection


def upstream_url(value):
    from platform_backend.infrastructure.vps.endpoints import (
        fallback_enabled,
        resolve_agent_endpoint,
    )

    if fallback_enabled(value):
        value = resolve_agent_endpoint(value)
    parsed = urlsplit(value)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Invalid agent endpoint")
    return urlunsplit(
        (
            "wss" if parsed.scheme == "https" else "ws",
            parsed.netloc,
            parsed.path.rstrip("/") + "/v1/terminal",
            "",
            "",
        )
    )
