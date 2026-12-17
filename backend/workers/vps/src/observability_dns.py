"""Publish ready observability placements through the serialized mesh DNS lane."""

import time

from platform_backend.common.errors import DomainError
from platform_backend.modules.observability.dns import RECORDS_KEY, site_dns_name
from platform_backend.modules.observability.recovery_staging import (
    is_staged,
    staged_operation,
)
from platform_backend.modules.observability.repository import ZoneRepository
from platform_backend.modules.observability.service import (
    allows_host,
    reconcile_disabled,
    scoped_job,
)
from platform_backend.modules.vps.repository import get_agent

from .bootstrap import publish_project_dns

KIND = "observability.dns"


def desired_records(store, config):
    records = {}
    for row in ZoneRepository(store).deployment_records():
        host = store.host(row["host_id"])
        if not host or host["status"] != "ready" or host["mesh_ip"] != row["mesh_ip"]:
            continue
        agent = get_agent(store, row["host_id"])
        if agent and (
            agent["status"] == "revoked" or agent.get("desired_status") == "revoked"
        ):
            continue
        name = site_dns_name(row["zone_id"], row["site"], config)
        operation = store.get_job(row["job_id"])
        if config.get(RECORDS_KEY, {}).get(name) == row["mesh_ip"] or (
            operation and operation["status"] == "succeeded"
        ):
            records[name] = row["mesh_ip"]
    return records


def needs_update(config, desired):
    return config.get(RECORDS_KEY, {}) != desired or any(
        config.get("dns_records", {}).get(name) != address
        for name, address in desired.items()
    )


def schedule_dns(store, *, now=None):
    if reconcile_disabled(store) or is_staged(store):
        return
    config = store.network()
    hub_id = (config.get("hub_host") or {}).get("id")
    if (
        not hub_id
        or not allows_host(store, hub_id)
        or not config.get("host_specs", {}).get(hub_id)
    ):
        return
    hub = store.host(hub_id)
    if (
        not hub
        or hub["status"] != "ready"
        or hub["mesh_ip"] != config.get("mesh_hub_ip")
    ):
        return
    if not needs_update(config, desired_records(store, config)):
        return
    if store.has_pending_job(hub_id, KIND):
        return
    bucket = int((time.time() if now is None else now) // 60)
    store.enqueue(hub_id, KIND, {}, str(bucket))


@scoped_job
def publish_observability_dns(store, job):
    if is_staged(store, before_execution=True):
        return staged_operation()
    config = store.network()
    if (config.get("hub_host") or {}).get("id") != job["host_id"]:
        raise DomainError("conflict", "Mesh DNS hub changed")
    desired = desired_records(store, config)
    if not needs_update(config, desired):
        return {"published": len(desired)}
    owned = config.get(RECORDS_KEY, {})
    records = config.setdefault("dns_records", {})
    project_owners = config.get("dns_record_owners", {})
    for name in desired:
        if name in project_owners or (
            name in records and records[name] != owned.get(name)
        ):
            raise DomainError("conflict", "Observability DNS name is already in use")
    for name, address in owned.items():
        if (
            name not in desired
            and records.get(name) == address
            and name not in project_owners
        ):
            records.pop(name)
    config[RECORDS_KEY] = desired
    config["state_dir"] = str(store.state_dir)
    config["_operation_id"] = job["id"]
    updated = publish_project_dns(config, desired, store=store)
    store.save_network(updated)
    return {"published": len(desired)}
