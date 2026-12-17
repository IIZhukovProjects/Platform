from __future__ import annotations

import json
import time

from platform_backend.common.errors import DomainError

from . import repository
from .access import agent_client, require_host
from .detachment import inventory_fingerprint, read_inventory, require_no_consumers
from .models import DetachCommand, HostChange
from .repository import identifier


def change_host(store, id: str, body: HostChange, if_match: str):
    row = require_host(store, id)
    public = json.loads(row["public"])
    if public.get("migrationId"):
        raise DomainError("conflict", "VPS configuration is locked by an unresolved migration")
    revision = public.get("revision", 1)
    if if_match != f'"{revision}"':
        raise DomainError("revision_mismatch", "VPS revision mismatch")
    renamed = body.name is not None and body.name != row["name"]
    changes = body.model_dump(exclude_none=True, exclude={"name"})
    if renamed:
        public["dnsName"] = public.get(
            "dnsName", row["name"] + ".vps.platform.internal"
        )
    if not changes and (not renamed):
        raise DomainError("invalid_input", "No supported changes")
    if row["status"] == "detached":
        raise DomainError("conflict", "VPS is detached")
    if body.labels and (
        len(body.labels) > 64
        or any((len(k) > 100 or len(v) > 500 for k, v in body.labels.items()))
    ):
        raise DomainError("invalid_input", "Label limits exceeded")
    public.update(changes, revision=revision + 1)
    changed = repository.patch_host_record(
        store,
        id,
        row["public"],
        body.name or row["name"],
        public,
        body.model_fields_set,
    )
    if not changed:
        raise DomainError("revision_mismatch", "Concurrent VPS change; reload")
    return require_host(store, id)


def create_detach_plan(store, id: str):
    require_no_consumers(store, id)
    row = require_host(store, id)
    if row["status"] != "ready":
        raise DomainError("conflict", "Only ready managed VPS can be detached")
    inventory = read_inventory(store, row)
    plan = {
        "planId": identifier("detach_plan"),
        "vpsId": id,
        "name": row["name"],
        "revision": json.loads(row["public"]).get("revision", 1),
        "expiresAt": time.time() + 600,
        "inventoryVersion": 1,
        "instances": inventory["instances"],
        "fingerprint": inventory_fingerprint(inventory),
    }
    repository.create_secret_setting(store, "detach:" + plan["planId"], plan)
    return {
        "planId": plan["planId"],
        "expiresAt": plan["expiresAt"],
        "instanceIds": [],
        "inventoryVersion": 1,
        "instances": inventory["instances"],
        "blockingReasons": [],
        "allowedDispositions": ["retain"],
        "networkRetained": True,
        "agentWillBeStopped": True,
        "volumesRetained": True,
    }


def request_detach(store, id: str, body: DetachCommand, idempotency_key: str):
    require_no_consumers(store, id)
    row = require_host(store, id)
    encrypted = repository.secret_setting(store, "detach:" + body.planId)
    if not encrypted:
        raise DomainError("not_found", "Detach plan not found")
    plan = store.decrypt(encrypted)
    if plan.get("inventoryVersion") != 1:
        raise DomainError("conflict", "Create a new delivery inventory detach plan")
    if plan["vpsId"] != id or plan["name"] != body.confirmName:
        raise DomainError("conflict", "Detach plan or confirmation does not match VPS")
    payload = {"plan": plan, "instanceDisposition": body.instanceDisposition}
    previous = repository.find_idempotent_job(
        store, id + ":vps.detach:" + idempotency_key
    )
    if previous:
        if json.loads(previous["input"]) != payload:
            raise DomainError("conflict", "Idempotency key payload mismatch")
        return dict(previous)
    if plan["expiresAt"] < time.time():
        raise DomainError("conflict", "Detach plan expired; create a new plan")
    if json.loads(row["public"]).get("revision", 1) != plan["revision"]:
        raise DomainError("conflict", "VPS changed after detach plan")
    try:
        job = store.enqueue(id, "vps.detach", payload, idempotency_key)
    except ValueError:
        raise DomainError("conflict", "Idempotency key payload mismatch")
    return job


def cancel_operation(store, id: str):
    job = store.get_job(id)
    if not job:
        raise DomainError("not_found", "Operation not found")
    if job["status"] == "queued":
        changed = repository.cancel_queued_job(store, id)
        if changed:
            return (store.get_job(id), None)
        job = store.get_job(id)
    if job["status"] != "running":
        raise DomainError("conflict", "Operation is already terminal")
    if job["kind"] not in (
        "vps.command",
        "vps.service-action",
    ):
        raise DomainError("conflict", "Operation has no safe cancellation point")
    row = require_host(store, job["host_id"])
    client = agent_client(store, row)
    try:
        receipt = client.request("POST", "/v1/commands/" + job["id"] + "/cancel", {})
    except Exception:
        raise DomainError(
            "conflict",
            "Agent could not confirm cancellation request; reconcile operation",
        )
    finally:
        client.close()
    return (store.get_job(id), receipt)


def register_host(
    store,
    name,
    incoming,
    labels,
    region,
    idempotency_key,
    *,
    enrollment_mode="automatic",
    actor=None,
):
    """Validate registration before atomically allocating a host and onboarding job."""
    if enrollment_mode not in ("automatic", "ssh-script"):
        raise DomainError("invalid_input", "Invalid enrollment mode")
    if bool(incoming.get("password")) == bool(incoming.get("private_key")):
        raise DomainError(
            "invalid_input", "Choose exactly one SSH password or privateKey"
        )
    if any(
        not key or len(key) > 100 or len(value) > 500 for key, value in labels.items()
    ):
        raise DomainError("invalid_input", "Label limits exceeded")
    if enrollment_mode == "ssh-script" and actor is not None:
        actor.require("vps.agent.manage")
        actor.require("vps.prepare")
    return repository.register_host(
        store,
        name,
        incoming,
        labels,
        region,
        idempotency_key,
        enrollment_mode=enrollment_mode,
        **({"actor": actor} if actor is not None else {}),
    )


def request_operation(store, identity, kind, payload, key, actor=None):
    row = require_host(store, identity)
    current = repository.ensure_agent(store, identity)
    if current["status"] == "revoked" or current.get("desired_status") == "revoked":
        raise DomainError("conflict", "Agent is revoked; SSH re-enrollment is required")
    if row["status"] == "detached":
        raise DomainError("conflict", "VPS is detached")
    if row["status"] != "ready" and kind != "vps.onboard":
        raise DomainError(
            "conflict", "VPS preparation must complete before sending commands"
        )
    try:
        return store.enqueue(identity, kind, payload, key, actor=actor)
    except ValueError as exc:
        raise DomainError("conflict", str(exc)) from None


def filter_hosts(store, filters):
    import re

    pairs = (
        [item.split("=", 1) for item in filters["labels"].split(",")]
        if filters.get("labels") is not None
        else []
    )
    if len(pairs) > 64 or any(len(pair) != 2 or not pair[0] for pair in pairs):
        raise DomainError("invalid_input", "Labels filter must be key=value pairs")
    if filters.get("availability") not in (None, "reachable", "unreachable", "unknown"):
        raise DomainError("invalid_input", "Invalid availability")
    cursor = filters.get("cursor")
    if cursor is not None and not re.fullmatch("[a-zA-Z0-9_-]{1,100}", cursor):
        raise DomainError("invalid_input", "Invalid VPS cursor")
    result = []
    for row in store.list_hosts():
        public, observation = json.loads(row["public"]), json.loads(row["observation"])
        observed = observation.get("observedAt")
        availability = (
            "reachable" if observed and time.time() - observed < 60 else "unknown"
        )
        values = {
            "preparationState": {
                "ready": "ready",
                "failed": "failed",
                "detached": "unprepared",
            }.get(row["status"], "preparing"),
            "maintenance": public.get("maintenance", False),
            "schedulingEnabled": public.get(
                "schedulingEnabled", row["status"] == "ready"
            )
            and row["status"] == "ready",
            "availability": availability,
            "region": (public.get("region") or {}).get("code"),
            "providerIntegrationId": None,
        }
        if any(
            filters.get(key) is not None and filters[key] != value
            for key, value in values.items()
        ):
            continue
        if (
            filters.get("q") is not None
            and filters["q"].lower() not in row["name"].lower()
        ):
            continue
        if not all(public.get("labels", {}).get(key) == value for key, value in pairs):
            continue
        if cursor is not None and row["id"] <= cursor:
            continue
        result.append(row)
    return result
