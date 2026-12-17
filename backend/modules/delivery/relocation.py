"""Conservative whole-environment relocation of managed HTTP replicas."""

from collections import Counter
import re

from platform_backend.common.errors import DomainError

from .planning import workload_resources


def validate_active(manifest, declared, previous, hosts):
    if not previous or not previous.instances:
        raise DomainError("conflict", "An active release is required for relocation")
    if set(hosts) & {e.vpsId for e in previous.instances}:
        raise DomainError("conflict", "Relocation destinations must exclude active source VPS")
    counts = Counter(e.component for e in previous.instances)
    if counts != {k: w.instances for k, w in declared.workloads.items()}:
        raise DomainError("conflict", "Reconcile the active replica set before relocation")
    for endpoint in previous.instances:
        component = manifest.components[endpoint.component]
        request = workload_resources(component, declared.workloads[endpoint.component])
        if (endpoint.releaseId != previous.releaseId or endpoint.image != component.image
                or endpoint.resources is not None and endpoint.resources != request):
            raise DomainError("conflict", "Active immutable release or resources differ; reconcile first")


def projections(capacity, reservations):
    from .contracts import RelocationCandidate
    keys = ("cpu", "memory", "disk")
    result = []
    for host in capacity:
        free = dict(zip(keys, (max(0, v) for v in (host.cpu, host.memory, host.disk))))
        peak = reservations.get(host.id, dict.fromkeys(keys, 0))
        if host.observed_at is None or host.observed_free is None:
            raise DomainError("conflict", "Capacity has no source observation")
        result.append(RelocationCandidate(vpsId=host.id, failureDomain=host.datacenter,
            architecture=host.architecture, observedAt=host.observed_at,
            observedFree=dict(zip(keys, host.observed_free)), admissionFree=free,
            additionalReservation=peak,
            predictedFree={key: max(0, free[key] - peak[key]) for key in keys}))
    return result


def require_capacity(plan, capacity):
    from .planning import ZERO, fits

    free = {h.id: (h.cpu, h.memory, h.disk) for h in capacity}
    for host, quota in plan.reservations.items():
        if not fits((quota.cpu, quota.memory, quota.disk), free.get(host, ZERO)):
            raise DomainError("conflict", "VPS quotas changed; create a new deployment plan")


def validate_proofs(endpoints, proofs, expected=None):
    if set(proofs) != {e.id for e in endpoints}:
        raise DomainError("conflict", "Source runtime proof is incomplete")
    for endpoint in endpoints:
        observed = proofs[endpoint.id]
        proof = observed.relocation
        if (not observed.containerId or not re.fullmatch(r"[0-9a-f]{64}", observed.containerId)
                or not proof or not proof.safe or proof.reasons
                or proof.imageReference != endpoint.image.reference):
            raise DomainError("conflict", "Source runtime is not proven stateless and unprivileged")
        try:
            publication = observed.publication(endpoint.containerPort or 0)
        except ValueError:
            raise DomainError("conflict", "Reconcile source publication before relocation") from None
        if publication != (endpoint.ip, endpoint.port):
            raise DomainError("conflict", "Source publication changed; reconcile first")
        if expected is not None:
            original = expected.get(endpoint.id)
            if (not original or original.containerId != observed.containerId
                    or original.relocation != proof):
                raise DomainError("revision_mismatch", "Source runtime changed; create a new relocation plan")


def validate_gateway_proof(gateway, proof, expected=None):
    if (not proof or not proof.containerId or not re.fullmatch(r"[0-9a-f]{64}", proof.containerId)
            or not proof.relocation or proof.portConflict):
        raise DomainError("conflict", "Managed gateway runtime proof is incomplete")
    try:
        publication = proof.publication(8080)
    except ValueError:
        raise DomainError("conflict", "Managed gateway has no stable publication") from None
    if publication != (gateway.ip, gateway.port):
        raise DomainError("revision_mismatch", "Managed gateway publication changed")
    if expected is not None and (proof.containerId != expected.containerId
            or proof.relocation.imageId != expected.relocation.imageId):
        raise DomainError("revision_mismatch", "Managed gateway runtime changed")
