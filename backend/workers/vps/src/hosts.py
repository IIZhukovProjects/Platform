from __future__ import annotations
import hashlib
import json
import time
from platform_backend.modules.vps import repository
from platform_backend.modules.vps.service import (
    agent_client as agent,
    project_fingerprint,
)


def run_host_job(store, job):
    if job["kind"] != "vps.detach":
        raise ValueError("Unsupported host workflow")
    from platform_backend.modules.traffic.repository import vps_public_consumers

    if vps_public_consumers(store.engine, job["host_id"]):
        raise ValueError("VPS still serves public traffic")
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
    client = agent(store, row)
    try:
        projects = client.request("GET", "/v1/projects")["projects"]
        if project_fingerprint(projects) != plan["fingerprint"]:
            raise ValueError("Project consumers changed after plan")
        if payload["instanceDisposition"] == "stop-owned":
            for project in projects:
                suffix = hashlib.sha256(project["projectId"].encode()).hexdigest()[:12]
                command_id = job["id"] + "_" + suffix
                result = client.request(
                    "POST",
                    "/v1/projects/" + project["projectId"] + "/down",
                    {"commandId": command_id, "timeoutSeconds": 300},
                )
                deadline = time.monotonic() + 310
                while (
                    result["status"] in ("queued", "running")
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.5)
                    result = client.request("GET", "/v1/commands/" + command_id)
                if result["status"] != "succeeded":
                    raise RuntimeError("Owned project stop did not succeed")
                owner = row["id"] + "/" + project["projectId"]
                if owner in store.network().get("dns_record_owners", {}).values():
                    from .dns import update_project_dns

                    update_project_dns(
                        store, row, project["projectId"], operation_id=job["id"]
                    )
    finally:
        client.close()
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
