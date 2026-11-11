"""Agent terminal WebSocket transport."""
from urllib.parse import urlsplit, urlunsplit


def upstream_connect(uri, token):
    import websockets

    return websockets.connect(
        uri,
        additional_headers={"Authorization": "Bearer " + token},
        max_size=16384,
        open_timeout=5,
        close_timeout=2,
        ping_interval=20,
    )


def upstream_url(value):
    from platform_backend.infrastructure.vps.endpoints import (
        fallback_enabled,
        resolve_agent_endpoint,
    )

    if fallback_enabled():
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
