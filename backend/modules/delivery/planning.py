"""Deterministic placement using measured headroom for old and new replicas."""

import json
import time
from dataclasses import dataclass

from platform_backend.common.errors import DomainError

from .contracts import ReplicaPlacement, WorkloadResources


@dataclass
class Capacity:
    id: str
    datacenter: str
    architecture: str
    cpu: float
    memory: int
    disk: int = 2**60
    total_cpu: float | None = None
    total_memory: int | None = None
    total_disk: int | None = None
    observed_at: float | None = None
    observed_free: tuple[float, int, int] | None = None


MIB = 1024**2


def workload_resources(component, workload):
    if workload.resources:
        return workload.resources
    return WorkloadResources(
        cpuCores=component.cpuCores,
        memoryMiB=(component.memoryReservationBytes + MIB - 1) // MIB,
        diskMiB=1,
    )


def start_order(manifest):
    ready, pending = [], set(manifest.components)
    while pending:
        layer = sorted(
            key
            for key in pending
            if set(manifest.components[key].clients.values()).issubset(ready)
        )
        layer = layer or sorted(pending)
        ready.extend(layer)
        pending.difference_update(layer)
    return ready


def amount(resources):
    return resources.cpuCores, resources.memoryMiB * MIB, resources.diskMiB * MIB


def add(left, right):
    return tuple(a + b for a, b in zip(left, right))


def subtract(left, right):
    return tuple(a - b for a, b in zip(left, right))


def fits(requested, available):
    return all(a <= b + 1e-8 for a, b in zip(requested, available))


ZERO = (0, 0, 0)


def placement(manifest, environment, hosts, previous=(), *, include_reservations=False):
    """Choose hosts and simulate start-before-stop against shared free capacity."""
    free = {h.id: (h.cpu, h.memory, h.disk) for h in hosts}
    limit = free.copy()
    peak = {h.id: ZERO for h in hosts}
    result = []
    for key in start_order(manifest):
        component, workload = manifest.components[key], environment.workloads[key]
        request = workload_resources(component, workload)
        demand = amount(request)
        old = [endpoint for endpoint in previous if endpoint.component == key]
        count = workload.placement.machines
        base, extra = divmod(workload.instances, count)
        selected, zones, ordinal = set(), set(), 0
        for index in range(count):
            replicas = base + (index < extra)
            candidates = sorted(
                (
                    host
                    for host in hosts
                    if host.id not in selected
                    and host.architecture == component.image.architecture
                    and (
                        len(zones) >= workload.placement.datacenters
                        or host.datacenter not in zones
                    )
                ),
                key=lambda host: (
                    any(ep.vpsId == host.id for ep in old),
                    free[host.id][1],
                    free[host.id][0],
                    host.id,
                ),
                reverse=True,
            )
            for target in candidates:
                remaining = old.copy()
                budget = free.copy()
                allocation = []
                maximum = peak[target.id]
                for offset in range(replicas):
                    if not fits(demand, budget[target.id]):
                        break
                    budget[target.id] = subtract(budget[target.id], demand)
                    maximum = tuple(
                        map(
                            max,
                            zip(maximum, subtract(limit[target.id], budget[target.id])),
                        )
                    )
                    replaced = next(
                        (ep for ep in remaining if ep.vpsId == target.id), None
                    )
                    if (
                        not replaced
                        and remaining
                        and len(remaining) >= workload.instances - ordinal - offset
                    ):
                        replaced = remaining[0]
                    if replaced:
                        remaining.remove(replaced)
                        if replaced.resources and replaced.vpsId in budget:
                            budget[replaced.vpsId] = add(
                                budget[replaced.vpsId],
                                (*amount(replaced.resources)[:2], 0),
                            )
                    allocation.append(
                        ReplicaPlacement(
                            component=key,
                            vpsId=target.id,
                            ordinal=ordinal + offset,
                            replaces=replaced.id if replaced else None,
                            resources=request,
                        )
                    )
                if len(allocation) == replicas:
                    free, old = budget, remaining
                    peak[target.id] = maximum
                    selected.add(target.id)
                    zones.add(target.datacenter)
                    result.extend(allocation)
                    ordinal += replicas
                    break
            else:
                raise DomainError(
                    "conflict",
                    f"{key}: incompatible architecture, insufficient VPS quotas or datacenters for {replicas} replica(s) "
                    f"at {request.memoryMiB} MiB and {request.cpuCores:g} CPU per replica",
                )
    if not include_reservations:
        return result
    return result, {
        host: {"cpu": max(0, cpu), "memory": max(0, memory), "disk": max(0, disk)}
        for host, (cpu, memory, disk) in peak.items()
        if any(n > 1e-8 for n in (cpu, memory, disk))
    }


def available(host, assigned):
    if not host or host["status"] != "ready" or not host["mesh_ip"]:
        raise DomainError("conflict", "Selected VPS is not ready on WireGuard")
    from platform_backend.modules.vps.migration_authority import require_scheduling_authority
    require_scheduling_authority(host)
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
    free = (cpu["cores"] * (1 - cpu["usageRatio"]), memory["availableBytes"],
            (observed.get("disk") or {}).get("freeBytes", 0))
    return Capacity(
        host["id"],
        zone,
        architecture,
        cpu["cores"] * (1 - cpu["usageRatio"]),
        memory["availableBytes"],
        (observed.get("disk") or {}).get("freeBytes", 0),
        cpu["cores"],
        memory["totalBytes"],
        (observed.get("disk") or {}).get("totalBytes"),
        observed_at=observed.get("observedAt"),
        observed_free=free,
    )
