"""Deliver the paired root intent through the existing native task protocol."""

import hashlib
import json
import math
import time

import httpx

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import ReceiptWaitExpired, checkpoint
from platform_backend.infrastructure.vps.client import agent_authority_scope
from platform_backend.infrastructure.vps.endpoints import AgentControlUnavailable
from platform_backend.modules.vps import service as state
from platform_backend.modules.vps.control_delivery import service_for_store


def control_retry_delay(store, job, error, *, service=None, clock=time.time):
    """Retry the same still-authorized task, without renewing its permission.

    apply_control reads the immutable native ID before any POST. A lost reply
    therefore resumes receipt observation; a 404 alone allows submission with
    the same ID/hash. Superseded, revoked and expired grants fail the normal
    authorizer and cannot be revived by this retry policy.
    """
    if job["kind"] != "agent.control.apply" or not isinstance(
        error, (ReceiptWaitExpired, AgentControlUnavailable, httpx.TransportError)
    ):
        return None
    try:
        request = (service or service_for_store(store)).authorize_job(job)
    except DomainError:
        return None
    expiry = request.get("expiresAt")
    if type(expiry) not in (int, float) or not math.isfinite(expiry):
        return None
    remaining = expiry - clock()
    if remaining <= 15:
        return None
    return min(30, 2 ** min(max(0, job["fence"]), 5), remaining - 15)


def apply_control(
    store, job, *, service=None, client_factory=None, timeout=180, pause=time.sleep
):
    service = service or service_for_store(store)
    request = service.authorize_job(job, read_key=True)
    identity = "ictrl_" + hashlib.sha256(job["id"].encode()).hexdigest()[:48]
    instance = (
        "internet-control-"
        + hashlib.sha256(
            json.dumps(
                [request["nodeId"], request["routeId"]], separators=(",", ":")
            ).encode()
        ).hexdigest()[:48]
    )
    task = dict(
        taskId=identity,
        instanceId=instance,
        fence=request["revision"],
        action="internet-control",
        payload=json.dumps(request, sort_keys=True, separators=(",", ":")),
    )
    client = (
        client_factory(request["nodeId"])
        if client_factory
        else state.agent_client(store, store.host(request["nodeId"]))
    )

    def authorize():
        checkpoint()
        state.authorize_queued_command(store, job)
        service.authorize_job(job)

    def send(method, path, body=None):
        authorize()
        with agent_authority_scope(authorize):
            return (
                client.request(method, path, body)
                if body is not None
                else client.request(method, path)
            )

    try:
        features = send("GET", "/v1/data/capabilities")
        if features.get("version") != 1 or "internet-control-v1" not in features.get(
            "features", []
        ):
            raise DomainError(
                "unavailable",
                "Install the checked VPN capability and agent with internet-control-v1",
            )
        try:
            status = send("GET", "/v1/data/tasks/" + identity)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                raise
            status = send("POST", "/v1/data/tasks", task)
        deadline = time.monotonic() + timeout
        while status["status"] in ("queued", "running"):
            if time.monotonic() >= deadline:
                raise ReceiptWaitExpired(
                    "Control task may be running; inspect its durable receipt"
                )
            pause(min(0.3, max(0, deadline - time.monotonic())))
            status = send("GET", "/v1/data/tasks/" + identity)
        if status["status"] != "succeeded":
            raise DomainError(
                "unavailable", "Control node did not confirm its delivery"
            )
        receipt = status["result"]
        allowed = {
            "nodeId",
            "routeId",
            "revision",
            "incarnation",
            "active",
            "expiresAt",
            "status",
        }
        if (
            set(receipt) != allowed
            or any(receipt[key] != request[key] for key in allowed - {"status"})
            or receipt["status"] != "configured"
        ):
            raise DomainError(
                "unavailable", "Control receipt does not match immutable delivery"
            )
        return {"receipt": receipt}
    except httpx.TransportError:
        raise ReceiptWaitExpired(
            "Control transport failed; inspect the durable task before retry"
        ) from None
    finally:
        client.close()
