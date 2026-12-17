"""Relay bounded host samples over the existing mandatory ICMP control hop."""

import json
import time

from platform_backend.infrastructure.http import create_http_client
from platform_backend.infrastructure.vps.client import (
    AgentClient,
    agent_authority_scope,
)
from platform_backend.infrastructure.vps.endpoints import resolver_scope
from platform_backend.modules.observability.host_relay_repository import (
    HostRelayRepository,
)
from platform_backend.modules.observability.host_samples import host_payload
from platform_backend.modules.observability.otlp_gateway import issue_host_token
from platform_backend.modules.observability.repository import (
    ZoneRepository,
    ingestion_port,
)


class HostMetricsRelay:
    def __init__(
        self,
        store,
        resolver,
        *,
        agent_factory=AgentClient,
        http_factory=create_http_client,
        clock=time.time,
    ):
        self.store, self.resolver = store, resolver
        self.repository = HostRelayRepository(store)
        self.agent_factory, self.http_factory, self.clock = (
            agent_factory,
            http_factory,
            clock,
        )

    def once(self):
        lease = self.repository.claim()
        if lease is None:
            return False
        host = lease["host"]

        def check():
            return self.repository.check(lease)

        try:
            check()
            credential = self.store.decrypt(host["credential"])
            with resolver_scope(self.resolver), agent_authority_scope(check):
                client = self.agent_factory(
                    json.loads(host["public"])["agentUrl"], credential["agent_token"]
                )
                try:
                    sample = client.request(
                        "GET", "/v1/telemetry/host?persistentFilesystems=true"
                    )
                finally:
                    client.close()
            check()
            payload = host_payload(
                sample, host, lease["authority"]["identity"], self.clock()
            )
            zones = ZoneRepository(self.store)
            site = next(
                (
                    r
                    for r in zones.deployment_records(lease["zone"])
                    if r["site"] == "primary"
                ),
                None,
            )
            if site is None:
                raise ValueError("Observability gateway is not deployed")
            gateway = self.store.host(site["host_id"])
            if (
                not gateway
                or gateway["status"] != "ready"
                or gateway["mesh_ip"] != site["mesh_ip"]
            ):
                raise ValueError("Observability gateway placement changed")
            endpoint = (
                f"http://{site['mesh_ip']}:{ingestion_port(site['id'])}/v1/metrics"
            )
            token = issue_host_token(
                bytes.fromhex(zones.signing_key(lease["zone"])), host["id"]
            )
            check()
            with self.http_factory(timeout=10) as http:
                response = http.post(
                    endpoint,
                    content=payload,
                    headers={
                        "Authorization": "Bearer " + token,
                        "Content-Type": "application/x-protobuf",
                    },
                )
                response.raise_for_status()
                if response.status_code not in (200, 202, 204):
                    raise ValueError("Host metrics were not accepted")
            check()
            self.repository.finish(
                lease,
                observed=sample["observedAt"],
                gateway=sample["_transport"].get("gatewayVpsId"),
            )
        except Exception as error:
            self.repository.finish(lease, error=type(error).__name__)
        return True

    def run(self, stop):
        while not stop.is_set():
            try:
                if not self.once():
                    stop.wait(5)
            except Exception as error:
                print("Host metrics relay error: " + type(error).__name__, flush=True)
                stop.wait(5)
