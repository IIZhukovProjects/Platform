"""Typed controller delivery over existing private agent auth/receipts, no shell."""

import hashlib
import json
import time
from types import SimpleNamespace

import httpx

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import ReceiptWaitExpired
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from platform_backend.infrastructure.vps.client import checked_agent_request
from platform_backend.modules.network.dns_receipt import (
    FEATURE,
    requirement,
    validate_receipt,
)
from platform_backend.modules.network.egress_contracts import NodeApplyReceipt
from platform_backend.modules.network.egress_repository import EgressRepository
from platform_backend.modules.network.egress_service import InternetEgressService
from platform_backend.modules.observability.repository import WorkloadRepository
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.secrets.repository import SecretRepository
from platform_backend.modules.secrets.service import SecretService
from platform_backend.modules.vps.service import agent_client


def service_for_store(store):
    catalog = ProjectRepository(store.engine)
    secrets = SecretService(
        SecretRepository(store.engine),
        catalog,
        EncryptedSecretStorage(store.config, store.cipher),
    )
    return InternetEgressService(
        EgressRepository(store.engine),
        catalog,
        store,
        secrets,
        SimpleNamespace(repository=WorkloadRepository(store.engine)),
    )


def apply_node(
    store, job, *, service=None, client_factory=None, timeout=120, pause=time.sleep
):
    service = service or service_for_store(store)
    request, _ = service.authorize_node_job(job)
    envelope = service.node_dispatch(job)
    identity = "iwg_" + hashlib.sha256(job["id"].encode()).hexdigest()[:48]
    task = dict(
        taskId=identity,
        instanceId="internet-node-" + request.nodeId,
        fence=(request.generation << 64) + (request.revision << 32) + request.sequence,
        action="internet-wg",
        payload=json.dumps(envelope, sort_keys=True, separators=(",", ":")),
    )
    client = (
        client_factory(request.nodeId)
        if client_factory
        else agent_client(store, store.host(request.nodeId))
    )

    def send(method, path, body=None):
        return checked_agent_request(
            client, lambda: service.authorize_node_job(job), method, path, body
        )

    try:
        capabilities = send("GET", "/v1/data/capabilities")
        if capabilities.get("version") != 1 or "internet-wg-v1" not in capabilities.get(
            "features", ()
        ):
            raise DomainError(
                "unavailable",
                "Enroll/upgrade the node: typed internet-wg-v1 capability is required",
            )
        ingress = requirement(envelope)
        if ingress is not None and FEATURE not in capabilities.get("features", ()):
            raise DomainError(
                "unavailable", "Upgrade the node: gateway DNS capability is required"
            )
        try:
            status = send("GET", "/v1/data/tasks/" + identity)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                raise
            if envelope["controllerView"]["validUntil"] <= service.clock():
                raise DomainError(
                    "unavailable",
                    "Node dispatch authority expired; issue a new sequence",
                ) from None
            status = send("POST", "/v1/data/tasks", task)
        deadline = time.monotonic() + timeout
        while status["status"] in ("queued", "running"):
            if time.monotonic() >= deadline:
                raise ReceiptWaitExpired(
                    "Node task may still be running; inspect before retry"
                )
            pause(min(0.3, max(0, deadline - time.monotonic())))
            status = send("GET", "/v1/data/tasks/" + identity)
        if status["status"] != "succeeded":
            raise DomainError(
                "unavailable", "Node did not confirm the requested WireGuard policy"
            )
        receipt = NodeApplyReceipt.model_validate(status["result"])
        if (
            receipt.nodeId,
            receipt.revision,
            receipt.generation,
            receipt.deviceRevision,
            receipt.devicePolicyHash,
        ) != (
            request.nodeId,
            request.revision,
            request.generation,
            request.catalog.revision,
            request.catalog.policyHash,
        ) or receipt.validUntil > envelope["controllerView"]["issuedAt"] + envelope[
            "controllerView"
        ]["configuration"]["deviceLeaseSeconds"] + 1:
            raise DomainError(
                "unavailable", "Node receipt does not match dispatched policy"
            )
        needed = ingress is not None and receipt.peers > 0
        if needed:
            validate_receipt(
                receipt.gatewayDNS,
                node=request.nodeId,
                generation=request.generation,
                revision=request.revision,
                sequence=request.sequence,
                interface=ingress["interface"],
                request=envelope,
                now=service.clock(),
                bound_sockets=2 * len(ingress["serverAddresses"]),
            )
        elif receipt.gatewayDNS is not None:
            raise DomainError("unavailable", "Unexpected gateway DNS proof")
        return {"receipt": receipt.model_dump(mode="json")}
    except httpx.TransportError:
        # A POST outcome can be unknown. Existing task ID/envelope are preserved.
        raise ReceiptWaitExpired(
            "Node transport failed; inspect the durable task receipt"
        ) from None
    finally:
        client.close()
