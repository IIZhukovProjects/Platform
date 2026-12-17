"""No-shell typed session reads through the existing authenticated native lane."""

import hashlib
import json
import time

import httpx

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import ReceiptWaitExpired
from platform_backend.infrastructure.vps.client import checked_agent_request
from platform_backend.modules.network.wg_sessions import Receipt, SessionOperations
from platform_backend.modules.network.wg_sessions_schema import FEATURE
from platform_backend.modules.vps.service import agent_client

from .internet_nodes import service_for_store


def read_sessions(
    store, job, *, service=None, client_factory=None, timeout=40, pause=time.sleep
):
    service = service or service_for_store(store)
    operations = SessionOperations(service)
    request, _ = operations.authorize_job(job)
    envelope = operations.dispatch(job)
    identity = "iwgs_" + hashlib.sha256(job["id"].encode()).hexdigest()[:48]
    instance = (
        "internet-wg-sessions-"
        + hashlib.sha256(
            json.dumps(
                [request.nodeId, request.generation], separators=(",", ":")
            ).encode()
        ).hexdigest()[:48]
    )
    task = dict(
        taskId=identity,
        instanceId=instance,
        fence=(request.generation << 64) + (request.revision << 32) + request.sequence,
        action="internet-wg-sessions",
        payload=json.dumps(envelope, sort_keys=True, separators=(",", ":")),
    )
    client = (
        client_factory(request.nodeId)
        if client_factory
        else agent_client(store, store.host(request.nodeId))
    )

    def send(method, path, body=None):
        return checked_agent_request(
            client, lambda: operations.authorize_job(job), method, path, body
        )

    try:
        features = send("GET", "/v1/data/capabilities")
        if features.get("version") != 1 or FEATURE not in features.get("features", []):
            raise DomainError(
                "unavailable",
                "Upgrade the enrolled node: typed WG session capability is required",
            )
        try:
            status = send("GET", "/v1/data/tasks/" + identity)
        except Exception as error:
            if getattr(error, "status_code", None) != 404:
                raise
            if envelope["controllerView"]["validUntil"] <= service.clock():
                raise DomainError(
                    "unavailable",
                    "Original WG session authority expired; issue a new sequence",
                ) from None
            status = send("POST", "/v1/data/tasks", task)
        deadline = time.monotonic() + timeout
        while status["status"] in ("queued", "running"):
            if time.monotonic() >= deadline:
                raise ReceiptWaitExpired(
                    "Session task may still run; inspect its immutable receipt"
                )
            pause(min(0.3, max(0, deadline - time.monotonic())))
            status = send("GET", "/v1/data/tasks/" + identity)
        if status["status"] != "succeeded":
            raise DomainError(
                "unavailable", "Node did not confirm the requested WG session page"
            )
        try:
            value = Receipt.model_validate(status["result"]).model_dump(mode="json")
        except (ValueError, TypeError, KeyError):
            raise DomainError(
                "unavailable", "Invalid bounded WG session receipt"
            ) from None
        expected = dict(
            nodeId=request.nodeId,
            revision=request.revision,
            generation=request.generation,
            sequence=request.sequence,
            deviceRevision=request.deviceRevision,
            devicePolicyHash=request.devicePolicyHash,
        )
        if (
            any(
                type(value[k]) is not type(v) or value[k] != v
                for k, v in expected.items()
            )
            or value["validUntil"] > envelope["controllerView"]["validUntil"]
            or value["page"]["observedAt"] > service.clock() + 2
            or len(value["page"]["events"]) > request.limit
        ):
            raise DomainError(
                "unavailable", "Session receipt differs from original authority"
            )
        if not value["reset"] and (
            value["page"]["epoch"] != request.resumeEpoch
            or value["page"]["fromCursor"] != request.afterCursor
        ):
            raise DomainError(
                "unavailable", "Session receipt differs from requested cursor"
            )
        return {"receipt": value}
    except httpx.TransportError:
        raise ReceiptWaitExpired(
            "Session read outcome is unknown; inspect the same task receipt"
        ) from None
    finally:
        client.close()
