"""Explicit network access, no environment proxies or metadata autodiscovery."""

import ipaddress
import socket
from agent.src.infrastructure.tracing import span
from platform_backend.common.errors import DomainError


class NetworkPolicy:
    def __init__(self, networks):
        self.networks = [
            ipaddress.ip_network(n.strip()) for n in networks.split(",") if n.strip()
        ]

    def address(self, host, port):
        with span("resolve database endpoint", attributes={"server.address": host, "server.port": port}):
            addresses = sorted(
                {r[4][0] for r in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
            )
        if not addresses or any(
            not any(ipaddress.ip_address(a) in n for n in self.networks)
            for a in addresses
        ):
            raise DomainError(
                "forbidden",
                "Database endpoint is outside PLATFORM_DATA_ALLOWED_NETWORKS",
            )
        return addresses[0]
