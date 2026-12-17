"""Reconcile public proxies and ACME independently of private ingress."""

import json
import time
from types import SimpleNamespace

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.infrastructure.execution import checkpoint
from platform_backend.modules.identity.repository import IdentityRepository
from platform_backend.modules.identity.service import Principal
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.traffic.repository import TrafficRepository
from platform_backend.modules.traffic.service import TrafficService
from platform_backend.modules.vps.service import active_host, agent_client

ADMIN = Principal("service:control", True)


def authorize(store, payload):
    if payload["requestedBy"] != "service:control":
        IdentityRepository(store.engine).principal(payload["requestedBy"]).require(
            "traffic.manage"
        )


def context(job, generation):
    return SimpleNamespace(job={**job, "generation": generation}, check=checkpoint)


def configuration(repository, pool, node):
    store = repository.store
    hosts = {n.vpsId: active_host(store, n.vpsId)[0] for n in pool.spec.nodes}
    allowed = {r.hostname for r in pool.spec.routes if r.tls == "automatic"}
    certs = {
        row["hostname"]: store.decrypt(row["credential"])
        for row in repository.certificate_records(pool.id)
        if row["hostname"] in allowed and row["expires_at"] > time.time()
    }
    upstreams = []
    for backend in pool.spec.backends:
        endpoints = []
        for replica in backend.replicas:
            if replica.state != "ready":
                continue
            host, _ = active_host(store, replica.vpsId)
            endpoints.append(
                {
                    "ip": host["mesh_ip"],
                    "port": replica.port,
                    "weight": replica.weight,
                    **({"backup": True} if replica.backup else {}),
                }
            )
        upstreams.append(
            {"id": backend.id, "algorithm": backend.algorithm, "endpoints": endpoints}
        )
    return {
        "poolId": pool.id,
        "revision": pool.revision,
        "enabled": True,
        "bindAddress": node.bindAddress,
        "httpPort": node.httpPort,
        "meshAddress": hosts[node.vpsId]["mesh_ip"],
        "challengeLeader": hosts[pool.spec.nodes[0].vpsId]["mesh_ip"],
        "backends": upstreams,
        # Older agents reject unknown fields, including false/default options.
        "routes": [
            {
                key: value
                for key, value in route.model_dump(exclude={"id"}).items()
                if key
                not in (
                    "stripPrefix",
                    "retryNonIdempotent",
                    "allowedMethods",
                    "maxBodyBytes",
                    "upstreamTimeoutSeconds",
                )
                or value not in (False, None)
            }
            for route in pool.spec.routes
        ],
        "certificates": certs,
        **(
            {"unavailablePage": pool.spec.unavailablePage.model_dump()}
            if pool.spec.unavailablePage
            else {}
        ),
    }


def apply_proxy(store, job):
    request = json.loads(job["input"])
    authorize(store, request)
    repository = TrafficRepository(store)
    record = repository.assignment(job["host_id"])
    if not record or record["job_id"] != job["id"]:
        return {"superseded": True}
    pool = repository.one(request["poolId"])
    agents = AgentTasks(store)
    # Pool revisions survive node removal. The assignment generation starts
    # over when the node joins again, while the agent retains its fence on disk.
    node = SimpleNamespace(instanceId="proxy-" + pool.id, vpsId=job["host_id"])
    if request["enabled"]:
        TrafficService(repository, ProjectRepository(store.engine)).validate(pool.spec)
        placement = next(n for n in pool.spec.nodes if n.vpsId == job["host_id"])
        payload = configuration(repository, pool, placement)
    else:
        host, _ = active_host(store, job["host_id"])
        # Disabled tasks carry no route configuration and never touch private ingress.
        payload = {
            "poolId": pool.id,
            "revision": pool.revision,
            "enabled": False,
            "bindAddress": "192.0.2.1",
            "meshAddress": host["mesh_ip"],
            "challengeLeader": host["mesh_ip"],
        }
    feature = (
        "public-proxy-page-v1"
        if request["enabled"] and pool.spec.unavailablePage
        else "public-proxy-v1"
    )
    required = {feature}
    if request["enabled"] and any(
        r.stripPrefix
        or r.retryNonIdempotent
        or r.allowedMethods is not None
        or r.maxBodyBytes is not None
        or r.upstreamTimeoutSeconds is not None
        for r in pool.spec.routes
    ):
        feature = "public-proxy-route-options-v1"
        required.add(feature)
    if request["enabled"] and any(
        r.backup for b in pool.spec.backends for r in b.replicas
    ):
        feature = "public-proxy-failover-v1"
        required.add(feature)
    if len(required) > 1:
        # Check before releasing an old listener during split/handoff.
        client = agents.client(node.vpsId)
        try:
            capabilities = client.request("GET", "/v1/data/capabilities")
            if capabilities.get("version") != 1 or not required <= set(
                capabilities.get("features", ())
            ):
                raise DomainError(
                    "unavailable", "Upgrade proxy agent for route options/failover"
                )
        finally:
            client.close()
    apply_feature = feature if len(required) == 1 else tuple(sorted(required))
    old_node = None
    if request.get("oldPoolId"):
        old_node = SimpleNamespace(
            instanceId="proxy-" + request["oldPoolId"], vpsId=job["host_id"]
        )
        old_context = context(job, request["oldRevision"])
        agents.call(
            old_node,
            "public-proxy",
            {
                "poolId": request["oldPoolId"],
                "revision": request["oldRevision"],
                "enabled": False,
                "bindAddress": "192.0.2.1",
                "meshAddress": payload["meshAddress"],
                "challengeLeader": payload["meshAddress"],
            },
            old_context,
            "release-old-public-listener",
            feature="public-proxy-v1",
        )
    try:
        result = agents.call(
            node,
            "public-proxy",
            payload,
            context(job, pool.revision),
            "apply-public-proxy",
            feature=apply_feature,
        )
    except Exception:
        if old_node is not None and request["enabled"]:
            agents.call(
                old_node,
                "public-proxy",
                {
                    **payload,
                    "poolId": request["oldPoolId"],
                    "revision": request["oldRevision"],
                },
                old_context,
                "restore-old-public-listener",
                feature=apply_feature,
            )
        raise
    repository.acknowledge(job["host_id"], job["id"], pool.revision)
    if not request["enabled"]:
        repository.release(job["host_id"], job["id"])
    return result


def issue_certificates(store, job):
    request = json.loads(job["input"])
    authorize(store, request)
    repository = TrafficRepository(store)
    pool = repository.one(request["poolId"])
    if pool.revision != request["revision"]:
        return {"superseded": True}
    deployments = repository.deployments(pool.id)
    if any(
        d.status != "succeeded" or d.appliedRevision != pool.revision
        for d in deployments
        if d.enabled
    ):
        raise DomainError("conflict", "All public proxies must be ready for ACME")
    if not pool.spec.nodes:
        return {"superseded": True}
    leader = pool.spec.nodes[0]
    node = SimpleNamespace(instanceId="cert-" + job["id"], vpsId=leader.vpsId)
    agents = AgentTasks(store)
    issued = []
    existing = {row["hostname"]: row for row in repository.certificate_records(pool.id)}
    for hostname in sorted(
        {r.hostname for r in pool.spec.routes if r.tls == "automatic"}
    ):
        checkpoint()
        if (
            hostname in existing
            and existing[hostname]["expires_at"] > time.time() + 30 * 86400
        ):
            continue
        response = agents.call(
            node,
            "public-certificate",
            {
                "poolId": pool.id,
                "revision": pool.revision,
                "hostname": hostname,
                "email": pool.spec.acmeEmail,
            },
            context(job, 1),
            "certificate-" + hostname,
            feature="public-proxy-v1",
        )
        certificate = x509.load_pem_x509_certificate(response["fullchain"].encode())
        key = serialization.load_pem_private_key(response["privateKey"].encode(), None)

        def public(value):
            return value.public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )

        if public(certificate.public_key()) != public(key.public_key()):
            raise ValueError("Certificate key mismatch")
        if hostname not in certificate.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value.get_values_for_type(x509.DNSName):
            raise ValueError("Certificate hostname mismatch")
        repository.save_certificate(
            pool.id,
            hostname,
            {"fullchain": response["fullchain"], "privateKey": response["privateKey"]},
            certificate.not_valid_after_utc.timestamp(),
        )
        issued.append(hostname)
    if issued:
        repository.retry(pool.id, ADMIN)
    return {"issued": issued}


def schedule_certificates(store):
    repository = TrafficRepository(store)
    for pool in repository.all():
        if not pool.spec.nodes:
            continue
        domains = {r.hostname for r in pool.spec.routes if r.tls == "automatic"}
        if not domains:
            continue
        existing = {
            row["hostname"]: row for row in repository.certificate_records(pool.id)
        }
        if all(
            h in existing and existing[h]["expires_at"] > time.time() + 30 * 86400
            for h in domains
        ):
            continue
        deployments = repository.deployments(pool.id)
        if not deployments or any(
            d.status != "succeeded" or d.appliedRevision != pool.revision
            for d in deployments
            if d.enabled
        ):
            continue
        repository.enqueue_certificates(pool.id, ADMIN, scheduled=True)


def observe_proxy(store, job):
    request = json.loads(job["input"])
    repository = TrafficRepository(store)
    assignment = repository.assignment(job["host_id"])
    if (
        not assignment
        or assignment["pool_id"] != request["poolId"]
        or not assignment["enabled"]
    ):
        return {"superseded": True}
    result = {
        "state": "unavailable",
        "checkedAt": time.time(),
        "errorCode": "PUBLIC_PROXY_AGENT_UNAVAILABLE",
    }
    try:
        host, _ = active_host(store, job["host_id"])
        client = agent_client(store, host)
        try:
            result = client.request(
                "GET", "/v1/public-proxy/" + request["poolId"] + "/status"
            )
        finally:
            client.close()
        metrics = result.get("metrics", {})
        result = {
            key: result.get(key)
            for key in ("state", "revision", "checkedAt", "errorCode")
        }
        if result["state"] not in {
            "absent",
            "stopped",
            "running",
            "degraded",
            "unavailable",
        }:
            raise ValueError("Invalid proxy status")
        result["checkedAt"] = time.time()
    except (DomainError, RuntimeError, httpx.HTTPError, ValueError, OSError):
        metrics = {}
        result = {
            "state": "unavailable",
            "checkedAt": time.time(),
            "errorCode": "PUBLIC_PROXY_AGENT_UNAVAILABLE",
        }
    repository.record_observation(job["host_id"], request["poolId"], result)
    from platform_backend.modules.observability.infrastructure_metrics import (
        InfrastructureMetrics,
    )

    InfrastructureMetrics(store).emit(
        {"platform_pool_id": request["poolId"], "platform_vps_id": job["host_id"]},
        {
            "platform_ingress_up": int(result["state"] == "running"),
            "platform_ingress_connections": metrics.get("activeConnections"),
        },
        {"platform_ingress_requests_total": metrics.get("requests")},
    )
    return result
