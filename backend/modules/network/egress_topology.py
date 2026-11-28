"""Compile explicitly assigned VPN links; VPS labels alone never grant access."""
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ExitPool(Spec):
    id: str = Field(min_length=1)
    exits: tuple[str, ...] = ()


class GatewayAssignment(Spec):
    vpsId: str = Field(min_length=1)
    roles: tuple[Literal["proxy", "ingress"], ...] = Field(min_length=1)
    poolId: str = Field(min_length=1)


class ClientAccess(Spec):
    sourceVpsId: str = Field(min_length=1)
    proxyVpsIds: tuple[str, ...] = ()


class InternetTopology(Spec):
    pools: tuple[ExitPool, ...] = ()
    gateways: tuple[GatewayAssignment, ...] = ()
    clients: tuple[ClientAccess, ...] = ()

    @model_validator(mode="after")
    def unique(self):
        for values in (tuple(p.id for p in self.pools),
                       tuple(g.vpsId for g in self.gateways),
                       tuple(c.sourceVpsId for c in self.clients)):
            if len(values) != len(set(values)):
                raise ValueError("Duplicate topology identity")
        for values in [*(p.exits for p in self.pools), *(g.roles for g in self.gateways),
                       *(c.proxyVpsIds for c in self.clients)]:
            if len(values) != len(set(values)):
                raise ValueError("Duplicate topology membership")
        return self


@dataclass(frozen=True)
class TransportAssignment:
    source_vps_id: str
    exit_vps_id: str
    consumers: frozenset[str]
    # This describes one authorized channel, not an automatically measured link.
    kind: str = "ssh-tun-over-wattun-icmp"


@dataclass(frozen=True)
class CompiledTopology:
    links: tuple[TransportAssignment, ...]
    client_proxy_access: tuple[tuple[str, str], ...]


def compile_topology(topology: InternetTopology, host_labels: dict[str, dict[str, str]]) -> CompiledTopology:
    """Read current VPS inventory supplied by the authorized Platform service.

    No addresses, keys, host identities or arbitrary commands are invented here.
    Empty pools produce no links; unassigned VPS never participates in a mesh.
    """
    pools = {pool.id: pool for pool in topology.pools}
    gateways = {gateway.vpsId: gateway for gateway in topology.gateways}

    def labels(ident):
        if ident not in host_labels:
            raise ValueError("Topology references an unknown VPS")
        result = host_labels[ident]
        region = result.get("region", "")
        if len(region) != 2 or not region.isascii() or not region.isalpha() or not region.isupper():
            raise ValueError("VPS requires a two-letter region label")
        if result.get("type") not in ("app", "vpn"):
            raise ValueError("VPS requires type=app or type=vpn")
        return result

    for pool in pools.values():
        for ident in pool.exits:
            value = labels(ident)
            if value.get("vpn.exit") != "true" or value["region"] == "RU":
                raise ValueError("VPN exit must be explicitly labelled as foreign")

    links = []
    for gateway in gateways.values():
        value = labels(gateway.vpsId)
        if gateway.poolId not in pools:
            raise ValueError("Gateway references an unknown exit pool")
        for role in gateway.roles:
            if value.get("vpn." + role) != "true":
                raise ValueError("Gateway role is not enabled in VPS labels")
        for exit_id in sorted(pools[gateway.poolId].exits):
            if gateway.vpsId == exit_id:
                raise ValueError("A transport link cannot target its own gateway")
            links.append(TransportAssignment(gateway.vpsId, exit_id, frozenset(gateway.roles)))

    access = []
    for client in topology.clients:
        labels(client.sourceVpsId)
        for proxy_id in client.proxyVpsIds:
            proxy = gateways.get(proxy_id)
            if not proxy or "proxy" not in proxy.roles:
                raise ValueError("Client access references an unassigned proxy")
            access.append((client.sourceVpsId, proxy_id))
    return CompiledTopology(tuple(sorted(links, key=lambda link: (link.source_vps_id, link.exit_vps_id))),
                            tuple(sorted(access)))
