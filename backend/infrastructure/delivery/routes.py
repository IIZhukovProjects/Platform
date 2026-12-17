"""WireGuard service gateway, DNS and public proxy integration."""

import hashlib
import time
from copy import deepcopy

from platform_backend.infrastructure import traced_http
from platform_backend.common.errors import DomainError
from platform_backend.modules.delivery.contracts import Gateway
from platform_backend.modules.delivery.management import fingerprint
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.traffic.models import (
    BackendPool,
    PoolSpec,
    Replica,
    Route,
)


def route_identity(env, key):
    return "delivery_" + hashlib.sha256(f"{env.id}/{key}".encode()).hexdigest()[:32]


def gateway_identity(env):
    return route_identity(env, "private")


def private_name(env):
    return f"{env.id.replace('_', '-')}.apps.platform.internal"


class Routes:
    gateway_id = staticmethod(gateway_identity)

    def __init__(self, store, traffic, agents):
        self.store, self.traffic, self.agents = store, traffic, agents

    def gateway(self, operation, env, host, endpoints, check, suffix, *, publication_port=None):
        routes = {}
        for endpoint in endpoints:
            routes.setdefault(endpoint.component, []).append(
                {"ip": endpoint.ip, "port": endpoint.port}
            )
        revision = fingerprint(routes)[:16]
        current = self.store.network()
        result = self.agents.call(
            operation,
            gateway_identity(env),
            host,
            "gateway",
            {
                "mesh": current.get("mesh_cidr", "10.77.0.0/24"),
                "routes": routes,
                "generation": revision,
                **({"publicationPort": publication_port} if publication_port is not None else {}),
            },
            check,
            suffix=suffix,
        )
        gateway = Gateway(vpsId=host, ip=result["ip"], port=result["port"])
        self.agents.ready(
            f"http://{gateway.ip}:{gateway.port}/__delivery_revision",
            check,
            expected=revision,
        )
        return gateway

    def dns(self, operation, env, gateway, check, suffix):
        network = self.store.network()
        job = self.store.enqueue(
            network["hub_host"]["id"],
            "network.delivery-dns",
            {
                "name": private_name(env),
                "ip": gateway.ip if gateway else None,
                "owner": gateway_identity(env),
            },
            operation["id"] + suffix,
        )
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            check()
            result = self.store.get_job(job["id"])
            if result["status"] == "succeeded":
                return
            if result["status"] not in {"queued", "running"}:
                from platform_backend.infrastructure.data.agent import TerminalAgentTaskFailed
                error = TerminalAgentTaskFailed if result["status"] == "failed" else DomainError
                raise error("unavailable", "Private DNS did not apply: " + job["id"])
            time.sleep(0.5)
        raise DomainError("unavailable", "Private DNS update timed out")

    def client_urls(self, env, gateway, manifest):
        return {
            key: f"http://{private_name(env)}:{gateway.port}/{key}"
            for key in manifest.components
        }

    def candidate(self, pool, app, env, config, declared, services, endpoints):
        old = deepcopy(pool.spec.model_dump())
        owned = {
            b["id"]
            for b in old["backends"]
            if b["applicationId"] == app.id
            and b["environmentId"] == env.id
            and b["id"].startswith("delivery_")
        }
        old["routes"] = [r for r in old["routes"] if r["backendPoolId"] not in owned]
        old["backends"] = [b for b in old["backends"] if b["id"] not in owned]
        targets = {
            route.target for hostname in declared.ingress for route in hostname.routes
        }
        for key in sorted(targets):
            backend = BackendPool(
                id=route_identity(env, key),
                projectId=app.projectId,
                applicationId=app.id,
                environmentId=env.id,
                serviceId=services[key],
                replicas=[
                    Replica(id=ep.id, vpsId=ep.vpsId, port=ep.port)
                    for ep in endpoints
                    if ep.component == key
                ],
            )
            old["backends"].append(backend.model_dump())
        for hostname in declared.ingress:
            domains = (
                [node.bindAddress for node in pool.spec.nodes]
                if config.publicIpIngress
                else [hostname.hostname]
            )
            for domain in domains:
                for route in hostname.routes:
                    item = Route(
                        id=route_identity(env, domain + route.pathPrefix),
                        hostname=domain,
                        pathPrefix=route.pathPrefix,
                        backendPoolId=route_identity(env, route.target),
                        tls="disabled" if config.publicIpIngress else hostname.tls,
                    )
                    old["routes"].append(item.model_dump())
        return PoolSpec.model_validate(old)

    def roll_public(self, identity, env, endpoints, check):
        pool = self.traffic.repository.one(identity)
        return self.apply_public(
            pool, self.replica_spec(pool.spec, env, endpoints), check
        )

    def removal_pools(self, app, env):
        return [pool.id for pool in self.traffic.repository.all() if any(
            b.applicationId == app.id and b.environmentId == env.id and b.id.startswith("delivery_")
            for b in pool.spec.backends)]

    def remove_public(self, app, env, check, *, pool_ids=()):
        """Remove only this environment's delivery-owned routes, preserving current shared state."""
        for pool in self.traffic.repository.all():
            owned = {b.id for b in pool.spec.backends if b.applicationId == app.id
                     and b.environmentId == env.id and b.id.startswith("delivery_")}
            if not owned and pool.id not in pool_ids:
                continue
            spec = pool.spec.model_copy(deep=True)
            spec.routes = [r for r in spec.routes if r.backendPoolId not in owned]
            spec.backends = [b for b in spec.backends if b.id not in owned]
            self.apply_public(pool, PoolSpec.model_validate(spec.model_dump()), check)

    def reconcile_public(self, env, endpoints, check, *, apply=True):
        endpoints = {endpoint.id: endpoint for endpoint in endpoints}
        changed = False
        for pool in self.traffic.repository.all():
            spec = pool.spec.model_copy(deep=True)
            owned = False
            for backend in spec.backends:
                if backend.environmentId != env.id or not backend.id.startswith("delivery_"):
                    continue
                owned = True
                for replica in backend.replicas:
                    endpoint = endpoints.get(replica.id)
                    if endpoint and endpoint.serviceId == backend.serviceId and endpoint.vpsId == replica.vpsId:
                        replica.port = endpoint.port
            if not owned:
                continue
            nodes = [node for node in self.traffic.repository.deployments(pool.id) if node.enabled]
            failed = any(node.status not in {"queued", "running", "succeeded"}
                         or (node.status == "succeeded" and node.appliedRevision != pool.revision)
                         for node in nodes)
            if spec != pool.spec or failed:
                changed = True
            if apply:
                if spec == pool.spec and failed:
                    self.traffic.reconcile(SYSTEM_EDGE, pool.id)
                # A previous attempt may already have saved the desired ports
                # while node acknowledgement is still pending. Never commit
                # runtime state before that configuration is actually applied.
                self.apply_public(pool, spec, check)
        return changed

    @staticmethod
    def replica_spec(spec, env, endpoints):
        by_service = {}
        for endpoint in endpoints:
            by_service.setdefault(endpoint.serviceId, []).append(
                Replica(id=endpoint.id, vpsId=endpoint.vpsId, port=endpoint.port)
            )
        data = spec.model_copy(deep=True)
        for backend in data.backends:
            if backend.environmentId == env.id and backend.id.startswith("delivery_"):
                backend.replicas = by_service.get(backend.serviceId, [])
        return data

    def restore_public(self, identity, env, snapshot, endpoints, check):
        current = self.traffic.repository.one(identity)
        baseline = PoolSpec.model_validate(snapshot)
        spec = current.spec.model_copy(deep=True)
        current_ids = {
            b.id
            for b in spec.backends
            if b.environmentId == env.id and b.id.startswith("delivery_")
        }
        saved = [
            b
            for b in baseline.backends
            if b.environmentId == env.id and b.id.startswith("delivery_")
        ]
        saved_ids = {b.id for b in saved}
        spec.backends = [b for b in spec.backends if b.id not in current_ids] + saved
        spec.routes = [r for r in spec.routes if r.backendPoolId not in current_ids] + [
            r for r in baseline.routes if r.backendPoolId in saved_ids
        ]
        spec = PoolSpec.model_validate(spec.model_dump())
        return self.apply_public(
            current, self.replica_spec(spec, env, endpoints), check
        )

    def probe_public(self, pool, config, declared, check):
        with traced_http.Client(timeout=5, trust_env=False) as client:
            for hostname in declared.ingress:
                for node in pool.spec.nodes:
                    domain = (
                        node.bindAddress
                        if config.publicIpIngress
                        else hostname.hostname
                    )
                    for route in hostname.routes:
                        # The live edge config is already acknowledged. Probe the
                        # real prefix for plain HTTP without needing public DNS.
                        if hostname.tls == "automatic" and not config.publicIpIngress:
                            continue
                        check()
                        response = client.get(
                            f"http://{node.bindAddress}:{node.httpPort}{route.pathPrefix}",
                            headers={"Host": domain},
                        )
                        if response.status_code >= 500:
                            raise DomainError(
                                "unavailable", "Public ingress probe failed"
                            )

    def apply_public(self, pool, spec, check):
        if pool.spec != spec:
            pool = self.traffic.update(SYSTEM_EDGE, pool.id, spec, pool.revision)
        deadline = time.monotonic() + 240
        certificates_requested = False
        while time.monotonic() < deadline:
            check()
            live = self.traffic.repository.one(pool.id)
            if live.revision != pool.revision and live.spec == pool.spec:
                pool = (
                    live  # ACME activation reapplies the same spec at a new revision.
                )
            if live.revision != pool.revision:
                raise DomainError("conflict", "Public proxy was concurrently edited")
            nodes = [
                node
                for node in self.traffic.repository.deployments(pool.id)
                if node.enabled
            ]
            if len(nodes) == len(pool.spec.nodes) and all(
                n.status == "succeeded" and n.appliedRevision == pool.revision
                for n in nodes
            ):
                expected = {r.hostname for r in spec.routes if r.tls == "automatic"}
                missing = expected - {
                    r["hostname"]
                    for r in self.traffic.repository.certificate_records(pool.id)
                    if r["expires_at"] > time.time()
                }
                if not missing:
                    return pool
                if not certificates_requested:
                    self.traffic.repository.enqueue_certificates(pool.id, SYSTEM_EDGE)
                    certificates_requested = True
            if any(n.status not in {"queued", "running", "succeeded"} for n in nodes):
                raise DomainError("unavailable", "Public proxy configuration failed")
            time.sleep(0.5)
        raise DomainError("unavailable", "Public proxy activation timed out")


# Existing VPS worker uses the platform control principal for internal edge updates.
SYSTEM_EDGE = Principal("service:control", True)
