from __future__ import annotations
import json
from platform_backend.common.errors import DomainError
from . import repository
from .models import *


def require_host(store, identity):
    row = store.host(identity)
    if row is None:
        raise DomainError("not_found", "VPS not found")
    return row


def agent_client(store, host):
    from platform_backend.infrastructure.vps.client import agent_connection

    public = json.loads(host["public"])
    if not public.get("agentUrl"):
        raise DomainError("conflict", "VPS agent is not ready")
    return agent_connection(
        public["agentUrl"], store.decrypt(host["credential"])["agent_token"]
    )


def active_host(store, identity):
    row = require_host(store, identity)
    agent = repository.ensure_agent(store, identity)
    if (
        agent["status"] == "revoked"
        or agent.get("desired_status") == "revoked"
        or row["status"] != "ready"
    ):
        raise DomainError("conflict", "VPS agent is not available")
    return (row, agent)


def agent_request(store, identity, method, path, payload=None):
    row, _ = active_host(store, identity)
    client = agent_client(store, row)
    try:
        return client.request(method, path, payload)
    except Exception:
        raise DomainError(
            "upstream_unavailable",
            "Agent unavailable; inspect connectivity and operation history",
        ) from None
    finally:
        client.close()
