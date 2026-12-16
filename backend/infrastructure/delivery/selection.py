"""Resolve the application VPS pool without granting access through discovery."""

import json
import math
import time

from platform_backend.common.errors import DomainError
from platform_backend.modules.delivery.planning import available
from platform_backend.modules.vps.repository import host_project_ids


def observation_valid(host):
    try:
        observed = json.loads(host["observation"])
        timestamp = observed["observedAt"]
        cpu, memory, disk = observed["cpu"], observed["memory"], observed["disk"]
        values = (
            timestamp,
            cpu["cores"],
            cpu["usageRatio"],
            memory["availableBytes"],
            memory["totalBytes"],
            disk["freeBytes"],
            disk["totalBytes"],
        )
        return (
            all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in values)
            and 0 <= time.time() - timestamp <= 180
            and cpu["cores"] > 0
            and cpu["usageRatio"] <= 1
            and 0 <= memory["availableBytes"] <= memory["totalBytes"]
            and memory["totalBytes"] > 0
            and 0 <= disk["freeBytes"] <= disk["totalBytes"]
            and disk["totalBytes"] > 0
        )
    except (KeyError, TypeError, ValueError):
        return False


def rejection(host, public, projects, project_id, protected_hosts):
    if host["id"] in protected_hosts:
        return (
            "VPS has a protected infrastructure role; select it manually after review"
        )
    if (public.get("labels") or {}).get("type") != "app":
        return "VPS is outside the application pool (type=app)"
    if projects and project_id not in projects:
        return "VPS is assigned to another project"
    if not observation_valid(host):
        return "VPS requires a fresh valid CPU, RAM and disk observation"
    try:
        available(host, ())
    except DomainError as exc:
        return str(exc)
    except (KeyError, TypeError, ValueError):
        return "VPS observation is incomplete"
    return None


def resolve_hosts(
    store, actor, app, config, connection, frozen_hosts=None, *, protected_hosts=()
):
    frozen = frozen_hosts is not None
    rows = (
        [store.host(ident, connection=connection) for ident in frozen_hosts]
        if frozen
        else store.list_hosts(connection=connection)
    )
    selected, decisions = [], []
    for host in rows:
        if host is None:
            raise DomainError(
                "revision_mismatch",
                "Planned VPS is no longer available; create a new plan",
            )
        projects = host_project_ids(store, host["id"], connection=connection)
        if not actor.allows("vps.read", projects):
            if frozen:
                raise DomainError(
                    "revision_mismatch", "Planned VPS access changed; create a new plan"
                )
            continue
        public = json.loads(host["public"])
        reason = rejection(host, public, projects, app.projectId, protected_hosts)
        decisions.append(
            dict(
                vpsId=host["id"],
                eligible=reason is None,
                reason=reason
                or "Eligible application VPS; final placement checks architecture, quotas and datacenters",
            )
        )
        if reason:
            if frozen:
                raise DomainError(
                    "revision_mismatch",
                    "Planned VPS eligibility changed; create a new plan",
                )
        else:
            selected.append(host["id"])
    if len(selected) > 32:
        raise DomainError(
            "conflict",
            "Application pool exceeds 32 VPS; narrow its project assignments",
        )
    # The internal resolved copy is never persisted as a manual configuration.
    return config.model_copy(update={"hosts": selected}), decisions
