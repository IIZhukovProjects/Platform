"""Terminal grant lifecycle and permissions; no HTTP/WebSocket objects."""

import hashlib
import hmac
import json
import secrets
import time
from platform_backend.common.errors import DomainError
from . import repository
from .access import require_host


def read_terminal(store, identity):
    raw = repository.secret_setting(store, "terminal:" + identity)
    if raw is None:
        raise DomainError("not_found", "Terminal session not found")
    return (raw, store.decrypt(raw))


def replace_terminal(store, identity, old, value):
    return repository.replace_secret_setting(store, "terminal:" + identity, old, value)


def authorize_terminal(store, host_id):
    host = require_host(store, host_id)
    if host["status"] != "ready" or not json.loads(host["public"]).get("agentUrl"):
        raise DomainError("conflict", "VPS agent is not ready")
    identity = repository.ensure_agent(store, host_id)
    if identity["status"] == "revoked" or identity.get("desired_status") == "revoked":
        raise DomainError("conflict", "Agent is revoked; terminal access is disabled")
    configured = repository.latest_config(store, host_id)
    if configured and (
        not store.decrypt(configured["encrypted_spec"])
        .get("agent", {})
        .get("terminalEnabled", False)
    ):
        raise DomainError("conflict", "Terminal is disabled by the host configuration")
    return host


def create_terminal(store, host_id, columns, rows, user_id="service:control"):
    authorize_terminal(store, host_id)
    token = secrets.token_urlsafe(32)
    now = time.time()
    value = {
        "id": repository.identifier("terminal"),
        "vpsId": host_id,
        "userId": user_id,
        "status": "ready",
        "columns": columns,
        "rows": rows,
        "tokenHash": hashlib.sha256(token.encode()).hexdigest(),
        "connectUntil": now + 120,
        "activeUntil": None,
        "createdAt": now,
        "startedAt": None,
        "finishedAt": None,
    }
    repository.create_secret_setting(store, "terminal:" + value["id"], value)
    return (value, token)


def revoke_terminal(store, identity):
    for _ in range(5):
        raw, value = read_terminal(store, identity)
        if value["status"] in ("revoked", "closed"):
            return
        value.update(status="revoked", finishedAt=time.time(), tokenHash="")
        if replace_terminal(store, identity, raw, value):
            return
    raise DomainError("conflict", "Terminal state changed concurrently; retry")


def claim_terminal(store, identity, token):
    raw, value = read_terminal(store, identity)
    if (
        value["status"] != "ready"
        or value["connectUntil"] <= time.time()
        or (
            not hmac.compare_digest(
                value["tokenHash"], hashlib.sha256(token.encode()).hexdigest()
            )
        )
    ):
        raise DomainError("conflict", "Grant rejected")
    value.update(
        status="active",
        startedAt=time.time(),
        activeUntil=time.time() + 300,
        tokenHash="",
    )
    if not replace_terminal(store, identity, raw, value):
        raise DomainError("conflict", "Grant already consumed")
    return value


def terminal_credentials(store, value):
    host = authorize_terminal(store, value["vpsId"])
    return (
        json.loads(host["public"])["agentUrl"],
        store.decrypt(host["credential"])["agent_token"],
    )


def terminal_active(store, identity, value):
    _, current = read_terminal(store, identity)
    agent = repository.ensure_agent(store, value["vpsId"])
    return (
        agent["status"] != "revoked"
        and agent.get("desired_status") != "revoked"
        and (current["status"] == "active")
        and (time.time() < value["activeUntil"])
    )


def close_terminal(store, identity):
    for _ in range(5):
        raw, value = read_terminal(store, identity)
        if value["status"] == "revoked":
            return
        value.update(status="closed", finishedAt=time.time())
        if replace_terminal(store, identity, raw, value):
            return
