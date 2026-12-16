from __future__ import annotations

import json
import time

from platform_backend.modules.vps import repository
from platform_backend.modules.vps.detachment import (
    inventory_fingerprint,
    read_inventory,
    require_no_consumers,
)
from platform_backend.modules.vps.service import agent_client as agent


def run_host_job(store, job):
    if job["kind"] != "vps.detach":
        raise ValueError("Unsupported host workflow")
    row = store.host(job["host_id"])
    payload = json.loads(job["input"])
    plan = payload["plan"]
    if row["status"] == "detached":
        return {"vpsId": row["id"], "detached": True, "networkRetained": True}
    if store.network().get("hub_host", {}).get("id") == row["id"]:
        raise ValueError("Cannot detach the active shared network hub")
    if plan["expiresAt"] < time.time():
        raise ValueError("Detach plan expired before execution")
    public = json.loads(row["public"])
    if plan["revision"] != public.get("revision", 1):
        raise ValueError("Host revision changed after plan")
    if plan.get("inventoryVersion") != 1 or payload["instanceDisposition"] != "retain":
        raise ValueError("Create a new delivery inventory detach plan")
    require_no_consumers(store, row["id"])
    inventory = read_inventory(store, row)
    if inventory_fingerprint(inventory) != plan["fingerprint"]:
        raise ValueError("Delivery inventory changed after plan")
    require_no_consumers(store, row["id"])
    client = agent(store, row)
    try:
        ack = client.request("POST", "/v1/lifecycle/detach", {"commandId": job["id"]})
        if not ack.get("revoked") or ack.get("status") != "scheduled":
            raise RuntimeError("Agent detach not acknowledged")
    finally:
        client.close()
    repository.update_agent(
        store, row["id"], status="revoked", desired_status="revoked"
    )
    result = {
        "managementStopped": True,
        "agentStopScheduled": True,
        "agentCredentialRevoked": True,
        "networkRetained": True,
        "containersRetained": payload["instanceDisposition"] == "retain",
    }
    public.update(
        agentUrl=None, schedulingEnabled=False, revision=public.get("revision", 1) + 1
    )
    store.save_host(row["id"], status="detached", public=json.dumps(public))
    return {"vpsId": row["id"], "detached": True, **result}
