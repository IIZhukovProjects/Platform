from __future__ import annotations

import json
import secrets
import time

from platform_backend.infrastructure.vps.client import AgentClient
from platform_backend.modules.vps import service as state
from platform_backend.modules.vps.repository import update_agent

from .jobs import bootstrap_configuration
from .readiness import await_identity


def _run_agent_job(store, job):
    host = store.host(job["host_id"])
    credentials = store.decrypt(host["credential"])
    public = json.loads(host["public"])
    payload = json.loads(job["input"])
    current_agent = state.ensure_agent(store, host["id"])
    action = job["kind"].removeprefix("agent.")
    if (
        current_agent["status"] == "revoked"
        or current_agent["desired_status"] == "revoked"
    ) and action not in ("revoke", "re-enroll"):
        raise RuntimeError("Agent credential is revoked; SSH recovery required")
    state.step(store, job["id"], action, "running", attempt=job["fence"])

    def client(token=None):
        if not public.get("agentUrl"):
            raise RuntimeError("Agent endpoint is not configured")
        return AgentClient(public["agentUrl"], token or credentials["agent_token"])

    def request(token, method, path, data=None):
        connection = client(token)
        try:
            return connection.request(method, path, data)
        finally:
            connection.close()

    software = None
    if action == "upgrade" and "mode" in payload:
        if payload["mode"] != "software-only":
            raise ValueError("Unsupported software upgrade mode")
        from .software_upgrade import install_software

        result, software = install_software(
            store, job, host, public, credentials, current_agent, request
        )
    elif action in ("upgrade", "re-enroll"):
        from .bootstrap import bootstrap_host

        if payload.get("version") != state.AGENT_VERSION:
            raise ValueError("Only bundled pinned agent version is installable")
        if action == "re-enroll":
            credentials["agent_token"] = credentials.get(
                "pending_reenrollment_token"
            ) or secrets.token_urlsafe(48)
            credentials["pending_reenrollment_token"] = credentials["agent_token"]
            store.save_host(host["id"], credential=store.encrypt(credentials))
        config = bootstrap_configuration(
            store,
            job,
            reset_agent_identity=action == "re-enroll",
            agent_version=state.AGENT_VERSION,
        )
        installed = bootstrap_host(
            {
                "id": host["id"],
                "name": host["name"],
                "dns_name": public.get("dnsName"),
                "mesh_ip": host["mesh_ip"],
                **credentials,
                "expected_fingerprint": public.get("hostKeyFingerprint")
                or credentials.get("expected_fingerprint"),
            },
            config,
        )
        if installed.get("network"):
            network = installed["network"]
            network.pop("_persist_spec", None)
            store.save_network(network)
        public["agentUrl"] = installed["agent_url"]
        store.save_host(host["id"], public=json.dumps(public), status="preparing")
        result = await_identity(
            lambda: request(None, "GET", "/v1/identity"), state.AGENT_VERSION
        )
        store.save_host(host["id"], status="ready")
        if action == "re-enroll":
            credentials.pop("pending_reenrollment_token", None)
            store.save_host(host["id"], credential=store.encrypt(credentials))
            update_agent(store, host["id"], status="unknown")
    elif action == "rotate-credential":
        if credentials.get("last_agent_rotation_id") == job["id"]:
            result = request(None, "GET", "/v1/identity")
        else:
            pending = credentials.get("pending_agent_rotation")
            if pending and pending["operationId"] != job["id"]:
                raise RuntimeError("Another credential rotation is pending")
            if not pending:
                pending = {"operationId": job["id"], "token": secrets.token_urlsafe(48)}
                credentials["pending_agent_rotation"] = pending
                store.save_host(host["id"], credential=store.encrypt(credentials))
            candidate = pending["token"]
            try:
                result = request(candidate, "GET", "/v1/identity")
            except Exception:
                request(
                    None,
                    "POST",
                    "/v1/lifecycle/credentials/prepare",
                    {"rotationId": job["id"], "newToken": candidate},
                )
                request(
                    candidate,
                    "POST",
                    "/v1/lifecycle/credentials/commit",
                    {"rotationId": job["id"]},
                )
                result = request(candidate, "GET", "/v1/identity")
            credentials.update(agent_token=candidate, last_agent_rotation_id=job["id"])
            credentials.pop("pending_agent_rotation", None)
            store.save_host(host["id"], credential=store.encrypt(credentials))
    elif action == "revoke":
        update_agent(store, host["id"], desired_status="revoked")
        result = request(None, "POST", "/v1/lifecycle/revoke", {"commandId": job["id"]})
        if result.get("revoked") is not True:
            raise RuntimeError("Agent revocation was not confirmed")
        update_agent(store, host["id"], status="revoked", desired_status="revoked")
        state.step(store, job["id"], action, "succeeded", attempt=job["fence"])
        state.audit(
            store,
            host["id"],
            job["kind"] + ".completed",
            actor="worker",
            operation_id=job["id"],
            details={"revoked": True},
        )
        return {
            "agentId": state.ensure_agent(store, host["id"])["id"],
            "revoked": True,
            "recovery": "ssh-re-enrollment",
        }
    elif action == "restart":
        before = request(None, "GET", "/v1/identity")
        receipt = request(
            None, "POST", "/v1/lifecycle/restart", {"commandId": job["id"]}
        )
        previous = receipt.get("previousBootId", before.get("bootId"))
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                result = request(None, "GET", "/v1/identity")
                if result.get("bootId") and result["bootId"] != previous:
                    break
            except Exception:
                pass
            time.sleep(1)
        else:
            raise RuntimeError(
                "Agent restart was scheduled but new process was not observed"
            )
    elif action == "check":
        result = request(None, "GET", "/v1/identity")
    else:
        raise ValueError("Unknown agent action")
    state.observe_agent(
        store, host["id"], result, allow_identity_change=action == "re-enroll"
    )
    if action == "re-enroll":
        update_agent(store, host["id"], desired_status="active")
    state.step(store, job["id"], action, "succeeded", attempt=job["fence"])
    state.audit(
        store,
        host["id"],
        job["kind"] + ".completed",
        actor="worker",
        operation_id=job["id"],
        details={"version": result.get("version"), **(software or {})},
    )
    return {
        **state.public_agent(state.ensure_agent(store, host["id"])),
        **(software or {}),
    }


def run_agent_job(store, job):
    try:
        return _run_agent_job(store, job)
    except Exception as exc:
        state.step(
            store,
            job["id"],
            job["kind"],
            "needs_attention",
            attempt=job["fence"],
            details={"code": type(exc).__name__},
        )
        state.audit(
            store,
            job["host_id"],
            job["kind"] + ".needs_attention",
            actor="worker",
            operation_id=job["id"],
            details={"code": type(exc).__name__},
        )
        raise
