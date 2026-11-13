"""Deterministic placement using measured headroom for old and new replicas."""

import json
import time
from dataclasses import dataclass

from platform_backend.common.errors import DomainError

from .contracts import ReplicaPlacement


@dataclass
class Capacity:
    id: str
    datacenter: str
    architecture: str
    cpu: float
    memory: int


def placement(manifest, environment, hosts):
    result = []
    for key, workload in sorted(
        environment.workloads.items(),
        key=lambda pair: (-pair[1].placement.machines, pair[0]),
    ):
        component = manifest.components[key]
        count = workload.placement.machines
        base, extra = divmod(workload.instances, count)
        selected, zones, ordinal = [], set(), 0
        for index in range(count):
            replicas = base + (index < extra)
            candidates = [
                host
                for host in hosts
                if host.id not in selected
                and host.architecture == component.image.architecture
                and host.cpu >= replicas * component.cpuCores
                and host.memory >= replicas * component.memoryReservationBytes
                and (
                    len(zones) >= workload.placement.datacenters
                    or host.datacenter not in zones
                )
            ]
            if not candidates:
                raise DomainError(
                    "conflict",
                    f"{key}: insufficient VPS, datacenters or rolling capacity "
                    f"({replicas} replica(s) need {replicas * component.cpuCores:.2f} CPU "
                    f"and {replicas * component.memoryReservationBytes // 1048576} MiB reserved per VPS)",
                )
            target = max(candidates, key=lambda host: (host.memory, host.cpu, host.id))
            target.cpu -= replicas * component.cpuCores
            target.memory -= replicas * component.memoryReservationBytes
            zones.add(target.datacenter)
            selected.append(target.id)
            result.extend(
                ReplicaPlacement(
                    component=key, vpsId=target.id, ordinal=ordinal + offset
                )
                for offset in range(replicas)
            )
            ordinal += replicas
    return result


def available(host, assigned):
    if not host or host["status"] != "ready" or not host["mesh_ip"]:
        raise DomainError("conflict", "Selected VPS is not ready on WireGuard")
    public, observed = json.loads(host["public"]), json.loads(host["observation"])
    if public.get("maintenance") or not public.get("schedulingEnabled", True):
        raise DomainError("conflict", "Selected VPS is unavailable for scheduling")
    if assigned and host["id"] not in assigned:
        raise DomainError("conflict", "Selected VPS is outside the project assignment")
    labels = public.get("labels") or {}
    zone = (
        labels.get("datacenter")
        or labels.get("zone")
        or (public.get("region") or {}).get("code")
    )
    if not zone:
        raise DomainError("conflict", "Selected VPS has no datacenter ID")
    runtime = observed.get("runtime") or {}
    if (
        not runtime.get("dockerVersion")
        or time.time() - observed.get("observedAt", 0) > 180
    ):
        raise DomainError("conflict", "Selected VPS has no fresh Docker observation")
    cpu = observed["cpu"]
    memory = observed["memory"]
    architecture = {"x86_64": "amd64", "aarch64": "arm64"}.get(
        observed["architecture"], observed["architecture"]
    )
    return Capacity(
        host["id"],
        zone,
        architecture,
        cpu["cores"] * (1 - cpu["usageRatio"]),
        memory["availableBytes"],
    )
