from __future__ import annotations
from .access import require_host
from platform_backend.common.errors import DomainError
from . import repository


def find_agent(store, identity):
    value = repository.agent_record(store, identity)
    if value is None:
        raise DomainError("not_found", "Agent not found")
    return value


def agent_for_host(store, identity):
    require_host(store, identity)
    return repository.ensure_agent(store, identity)


def list_agents(store):
    for host in store.list_hosts():
        repository.ensure_agent(store, host["id"])
    return repository.agent_records(store)


def request_agent_action(store, identity, action, version, revision, key, *, software_source=None, actor=None):
    agent_for_host(store, identity)
    if software_source is not None and actor is not None:
        actor.require("vps.agent.manage")
    return repository.enqueue_agent_action(
        store, identity, action, version, revision, key,
        software_source=software_source, actor=actor,
    )
