"""Dispatch typed Docker tasks over the established WireGuard agent transport."""

import json
import os
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
from platform_backend.infrastructure import traced_http
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import AgentTasks


class Agents:
    def __init__(self, store):
        self.store = store
        self.tasks = AgentTasks(store)

    def observe(self, host, identities, *, relocation=False):
        from platform_backend.modules.delivery.contracts import RuntimeObservation

        client = self.tasks.client(host)
        result = {}
        try:
            for start in range(0, len(identities), 64):
                batch = identities[start:start + 64]
                query = {"ids": batch, **({"relocation": "true"} if relocation else {})}
                body = client.request("GET", "/v1/delivery/instances?" + urlencode(query, doseq=True))
                rows = [RuntimeObservation.model_validate(row) for row in body["instances"]]
                if len(rows) != len(batch) or {row.id for row in rows} != set(batch):
                    raise ValueError("Agent workload observations do not match request")
                address = self.store.host(host)["mesh_ip"]
                if any(row.running and row.ip != address for row in rows):
                    raise ValueError("Workload address differs from assigned VPS")
                result.update((row.id, row) for row in rows)
            return result
        finally:
            client.close()

    def relocation_proofs(self, endpoints):
        result = {}
        for host in sorted({e.vpsId for e in endpoints}):
            client = self.tasks.client(host)
            try:
                features = client.request("GET", "/v1/data/capabilities").get("features", ())
                if "delivery-relocation-proof-v1" not in features:
                    raise DomainError("conflict", "Upgrade source agent for safe relocation")
            finally:
                client.close()
            result.update(self.observe(host, [e.id for e in endpoints if e.vpsId == host], relocation=True))
        return result

    def call(self, operation, identity, host, action, payload, check, *, suffix=""):
        node = SimpleNamespace(instanceId=identity, vpsId=host)
        context = SimpleNamespace(
            job={
                "id": operation["id"],
                "generation": operation["sequence"],
                "fence": 1,
            },
            check=check,
        )
        if action == "command":
            client = self.tasks.client(host)
            try:
                features = client.request("GET", "/v1/data/capabilities").get("features", ())
            finally:
                client.close()
            if "delivery-command-logs-v1" in features:
                payload = {**payload, "captureLogs": True}
        if action == "gateway" and "publicationPort" in payload:
            feature = "delivery-gateway-publication-v1"
        else:
            feature = "delivery-relocation-proof-v1" if ("expectedContainerId" in payload or "expectedImageId" in payload) else "delivery-v1"
        return self.tasks.call(
            node,
            "delivery-" + action,
            payload,
            context,
            action + suffix,
            feature=feature,
        )

    def verify(self, hosts, *, rolling=False):
        for host in sorted(hosts):
            client = self.tasks.client(host)
            try:
                result = client.request("GET", "/v1/data/capabilities")
                required = "delivery-rolling-v1" if rolling else "delivery-v1"
                if required not in result.get("features", ()):
                    raise DomainError("conflict", "Upgrade agent on VPS " + host)
            finally:
                client.close()

    def docker_payload(self, component, env, resources=None):
        registry_file = os.environ.get("PLATFORM_DELIVERY_PULL_CREDENTIAL_FILE")
        value = {
            "image": component.image.reference,
            "env": env,
            "cpu": component.cpuCores,
            "memory": component.memoryBytes,
            "memoryReservation": component.memoryReservationBytes,
            "port": component.httpPort,
            "dns": self.store.network()["mesh_hub_ip"],
        }
        if resources is not None:
            value.update(cpu=resources.cpuCores, memory=resources.memoryMiB * 1024**2)
        if registry_file:
            with open(registry_file) as file:
                value["registry"] = json.load(file)
        return value

    @staticmethod
    def ready(url, check, *, expected=None, timeout=240):
        deadline = time.monotonic() + timeout
        with traced_http.Client(timeout=3, trust_env=False, follow_redirects=False) as client:
            while time.monotonic() < deadline:
                check()
                try:
                    response = client.get(url)
                    if response.is_success and (
                        expected is None or response.text == expected
                    ):
                        return
                except httpx.TransportError:
                    pass
                time.sleep(0.5)
        raise DomainError("unavailable", "HTTP readiness did not pass")
