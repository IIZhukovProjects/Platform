"""Single-node data relocation owned by a durable VPS migration parent."""

import hashlib
from contextlib import nullcontext
import json
from platform_backend.common.errors import DomainError
from .infra_repository import public_job
from .models import NodeAssignment


def node_hash(node):
    return hashlib.sha256(json.dumps(node.model_dump(mode="json"), sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def require_parent(connection, request, source):
    from platform_backend.modules.vps.migration_authority import require_data_migration
    require_data_migration(connection, request["migrationId"], source.vpsId,
                           request["targetVpsId"], source.id, request["nodeHash"])
    from platform_backend.modules.vps.migration_authority import require_parent as parent
    return parent(connection, request["migrationId"], source.vpsId, request["targetVpsId"])


def preflight(service, principal, cluster_id, request, records, *, preview=False):
    principal.require("data.placement.approve")
    if not principal.admin:
        raise DomainError("forbidden", "VPS migration requires a platform administrator")
    cluster = service._visible(principal, records, cluster_id, "data.cluster.manage")
    nodes = [node for node in records.all("nodes") if node.clusterId == cluster_id]
    if (cluster.management != "managed" or cluster.profile != "single"
            or cluster.kind not in ("postgresql", "kv", "s3") or len(nodes) != 1
            or nodes[0].id != request["nodeId"]):
        raise DomainError("conflict", "Relocation supports one managed single-node cluster")
    source = nodes[0]
    if cluster.revision != request["expectedRevision"] or node_hash(source) != request["nodeHash"]:
        raise DomainError("revision_mismatch", "Data relocation input changed")
    if source.vpsId == request["targetVpsId"]:
        raise DomainError("invalid_input", "Data relocation requires another VPS")
    if cluster.phase not in ("ready", "degraded", "stopped"):
        raise DomainError("conflict", "Cluster is not available for relocation")
    if not preview:
        require_parent(records.connection, request, source)
    if records.jobs(statuses=("queued", "running", "outcome-unknown"), cluster_id=cluster_id):
        raise DomainError("conflict", "Finish existing data operations first")
    host = service.store.host(request["targetVpsId"], connection=records.connection)
    if not host or not host.get("mesh_ip"):
        raise DomainError("conflict", "Destination must be enrolled on the mesh")
    all_nodes = records.all("nodes")
    sizing = {key: getattr(source, key) for key in ("cpu", "memoryBytes", "diskBytes")}
    from platform_backend.modules.vps.migration_authority import migration_scope
    scope = nullcontext() if preview else migration_scope(request["migrationId"])
    with scope:
        if not service._capacity(host, all_nodes, sizing):
            raise DomainError("conflict", "Destination lacks fresh reserved capacity")
    ports = free_ports(host, all_nodes, records.catalog.all("connections"))
    if not ports:
        raise DomainError("conflict", "No free data port block on destination")
    destination = source.model_copy(update={
        "vpsId": host["id"], "address": host["mesh_ip"],
        "port": source.port if source.port in ports else min(ports),
    })
    return source, destination


def free_ports(host, nodes, connections):
    from .placement_ports import free_blocks
    return free_blocks(host, nodes, connections)


def request_relocation(service, principal, cluster_id, request, key):
    principal.require("data.placement.approve")
    if not principal.admin:
        raise DomainError("forbidden", "VPS migration requires a platform administrator")

    def previous(records):
        old = records.by_key(hashlib.sha256((principal.user_id + ":" + key).encode()).hexdigest())
        if old is None:
            return None
        original = service.store.decrypt(old["request"])
        if (old["action"] != "relocate" or old["clusterId"] != cluster_id
                or original.get("migrationInput") != request):
            raise DomainError("conflict", "Idempotency key belongs to another request")
        service._visible(principal, records, cluster_id, "data.cluster.manage")
        return public_job(old)

    with service.repository.transaction() as records:
        old = previous(records)
        if old:
            return old
        source, destination = preflight(service, principal, cluster_id, request, records)
    # Native I/O outside the catalog transaction. All authority inputs are
    # checked again afterwards, so this read cannot authorize a stale write.
    measured = check_agent_capabilities(service.store, source, destination)
    with service.repository.transaction() as records:
        old = previous(records)
        if old:
            return old
        source, destination = preflight(service, principal, cluster_id, request, records)
        cluster = records.catalog.one("clusters", cluster_id)
        parent = require_parent(records.connection, request, source)
        approved = next(item["payload"].get("footprint") for item in parent["items"] if item["kind"] == "data" and item["payload"]["node"]["id"] == source.id)
        if approved is None:
            raise DomainError("conflict", "Create a measured data migration plan")
        validate_footprint(measured, approved)
        from platform_backend.modules.vps.migration_authority import migration_scope
        with migration_scope(request["migrationId"]):
            return service._enqueue(records, principal.user_id, cluster, "relocate", {
                "migrationInput": request, "sourceNode": source.model_dump(mode="json"),
                "destinationNode": destination.model_dump(mode="json"), "footprint": approved,
            }, key)


def execute(provisioner, ctx):
    from platform_backend.infrastructure.data.cold_transfer import relocate_single
    source = NodeAssignment.model_validate(ctx.request["sourceNode"])
    destination = NodeAssignment.model_validate(ctx.request["destinationNode"])
    request = ctx.request["migrationInput"]

    def authorize(records, cluster):
        require_parent(records.connection, request, source)
        if cluster.generation != ctx.job["generation"]:
            raise DomainError("revision_mismatch", "Data relocation generation changed")

    from platform_backend.modules.vps.migration_authority import migration_scope
    with migration_scope(request["migrationId"]):
        return relocate_single(provisioner, ctx, source, destination, authorize)


def check_agent_capabilities(store, source, destination):
    from platform_backend.infrastructure.data.agent import AgentTasks
    clients = AgentTasks(store)
    measured = None
    for node in (source, destination):
        client = clients.client(node.vpsId)
        try:
            features = client.request("GET", "/v1/data/capabilities").get("features", ())
            if "cold-data-volume-v1" not in features:
                raise DomainError("conflict", "Upgrade both data migration agents for cold-data-volume-v1")
            if node is destination:
                if "cold-data-target-v1" not in features:
                    raise DomainError("conflict", "Upgrade destination agent for read-only cold target admission")
                require_empty_target(client, destination.instanceId)
            if node is source:
                measured = client.request("GET", "/v1/data/instances/" + source.instanceId + "/cold-footprint")
        finally:
            client.close()

    if measured.get("sourceFreeBytes", 0) < measured["sourceStagingMaxBytes"]:
        raise DomainError("conflict", "Source lacks free space for measured migration staging")
    host = store.host(destination.vpsId)
    disk_free = json.loads(host["observation"]).get("disk", {}).get("freeBytes", 0)
    if disk_free < max(source.diskBytes, measured["targetStagingMaxBytes"]):
        raise DomainError("conflict", "Destination lacks measured migration staging space")
    return measured

def validate_footprint(actual, planned):
    for key in ("dataBytes", "entries", "imageBytes", "volumeArchiveMaxBytes", "imageArchiveMaxBytes", "sourceStagingMaxBytes", "targetStagingMaxBytes"):
        if type(actual.get(key)) is not int or actual[key] < 0 or actual[key] > planned.get(key, -1):
            raise DomainError("revision_mismatch", "Data footprint exceeds the approved migration reservation")
    if sorted(actual["images"]) != sorted(planned["images"]):
        raise DomainError("revision_mismatch", "Source engine image identities changed")


def require_empty_target(client, instance_id):
    proof = client.request("GET", "/v1/data/instances/" + instance_id + "/cold-target")
    if not isinstance(proof, dict) or proof.get("available") is not True:
        raise DomainError("conflict", "Cold migration destination identity is already occupied; source was not stopped")
