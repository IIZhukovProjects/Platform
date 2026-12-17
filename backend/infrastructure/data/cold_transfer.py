"""Checkpointed offline bytes transfer. Catalog switch remains a separate CAS.

The calling migration owns source writer fencing and both source/target node
reservations. This helper never changes node/resource/grant identities or starts
containers. Archives on source remain available for recovery.
"""

import hashlib
import json
from types import SimpleNamespace

from platform_backend.common.errors import DomainError


def transfer_volume(agents, source, destination, ctx, *, max_bytes):
    if source.vpsId == destination.vpsId or source.instanceId != destination.instanceId:
        raise DomainError("conflict", "Cold migration requires the same identity on a different VPS")
    proof = ctx.request.setdefault("coldTransfer", {})
    if not proof:
        proof.update(source=source.vpsId, target=destination.vpsId,
                     instanceId=source.instanceId, snapshotId="cold-" + ctx.job["id"])
        ctx.save()
    if (proof["source"], proof["target"], proof["instanceId"]) != (
            source.vpsId, destination.vpsId, source.instanceId):
        raise DomainError("conflict", "Cold migration checkpoint belongs to another placement")
    snapshot = proof["snapshotId"]
    bounds = ctx.request.get("footprint")
    image_limit = bounds["imageArchiveMaxBytes"] if bounds else max_bytes
    if bounds:
        max_bytes = bounds["volumeArchiveMaxBytes"]
        from platform_backend.modules.data.relocation import validate_footprint
        client = agents.client(source.vpsId)
        try:
            validate_footprint(client.request("GET", "/v1/data/instances/" + source.instanceId + "/cold-footprint"), bounds)
        finally:
            client.close()
    if "archive" not in proof:
        from platform_backend.modules.data.relocation import require_empty_target
        target_client = agents.client(destination.vpsId)
        try:
            require_empty_target(target_client, destination.instanceId)
        finally:
            target_client.close()
        agents.call(source, "stop", {}, ctx, "cold-source-stop")
        if bounds:
            client = agents.client(source.vpsId)
            try:
                validate_footprint(client.request("GET", "/v1/data/instances/" + source.instanceId + "/cold-footprint"), bounds)
            finally:
                client.close()
        status = agents.call(source, "cold-volume-status", {}, ctx, "cold-source-proof",
                             feature="cold-data-volume-v1")
        proof["serviceImages"] = status.get("serviceImages", {})
        proof["sourceContainers"] = status.get("containers", [])
        ctx.save()
        archive = agents.call(source, "cold-volume-export", {
            "snapshotId": snapshot, "expectedImages": status["images"], "maxBytes": max_bytes,
        }, ctx, "cold-source-export", feature="cold-data-volume-v1")
        proof["archive"] = archive
        ctx.save()
    if "engineArchive" not in proof:
        proof["engineArchive"] = agents.call(source, "cold-image-export", {
            "snapshotId": snapshot + "-images", "expectedImages": proof["archive"]["images"],
            "maxBytes": image_limit,
        }, ctx, "cold-engine-export", feature="cold-data-volume-v1")
        ctx.save()
    if not proof.get("engineLoaded"):
        engine = proof["engineArchive"]
        target = SimpleNamespace(vpsId=destination.vpsId, directory="restore")
        chunks, digest, size = [], hashlib.sha256(), 0
        for index, block in enumerate(agents.export(source, snapshot + "-images")):
            ctx.check()
            digest.update(block)
            size += len(block)
            if size > image_limit:
                raise DomainError("conflict", "Engine archive exceeds reserved staging space")
            agents.upload(target, snapshot + "-images", index, block, restore=True)
            chunks.append({"index": index, "size": len(block), "sha256": hashlib.sha256(block).hexdigest()})
        if digest.hexdigest() != engine["sha256"] or size != engine["size"]:
            raise DomainError("unavailable", "Engine archive checksum changed")
        agents.publish(target, snapshot + "-images", chunks, restore=True)
        agents.call(destination, "cold-image-import", {
            "snapshotId": snapshot + "-images", "expectedImages": proof["archive"]["images"],
            "maxBytes": image_limit, "sha256": engine["sha256"],
        }, ctx, "cold-engine-import", feature="cold-data-volume-v1")
        proof["engineLoaded"] = True
        ctx.save()
    archive = proof["archive"]
    if not proof.get("uploaded"):
        target = SimpleNamespace(vpsId=destination.vpsId, directory="restore")
        chunks = []
        digest = hashlib.sha256()
        size = 0
        for index, block in enumerate(agents.export(source, snapshot)):
            ctx.check()
            digest.update(block)
            size += len(block)
            agents.upload(target, snapshot, index, block, restore=True)
            chunks.append({"index": index, "size": len(block),
                           "sha256": hashlib.sha256(block).hexdigest()})
        if size != archive["size"] or digest.hexdigest() != archive["sha256"]:
            raise DomainError("unavailable", "Cold source export checksum changed")
        agents.publish(target, snapshot, chunks, restore=True)
        proof["uploaded"] = True
        ctx.save()
    if not proof.get("imported"):
        agents.call(destination, "cold-volume-import", {
            "snapshotId": snapshot, "sha256": archive["sha256"],
            "expectedImages": archive["images"], "maxBytes": max_bytes,
        }, ctx, "cold-target-import", feature="cold-data-volume-v1")
        proof["imported"] = True
        ctx.save()
    return dict(proof)


def relocate_single(provisioner, ctx, source, destination, authorize):
    """Move one fenced single-node cluster, retaining all catalog identities.

    ``authorize(records, cluster)`` must verify a durable coordinator-owned writer
    fence, capacity reservation and source/target revisions, and refuse external
    consumers. It runs under catalog authority before effects and before cutover.
    No public request payload is accepted as evidence of quiescence.
    """
    import json
    import time
    from platform_backend.modules.data.repository import now

    if destination.id != source.id or destination.clusterId != source.clusterId:
        raise DomainError("conflict", "Cold migration must preserve node and cluster identity")
    with ctx.transaction() as records:
        cluster = records.catalog.one("clusters", source.clusterId)
        authorize(records, cluster)
        nodes = [node for node in records.all("nodes") if node.clusterId == cluster.id]
        prior = ctx.request.get("coldCatalog")
        if prior and cutover_matches(prior, cluster, nodes, [
                row for row in records.catalog.all("connections") if row.clusterId == cluster.id
        ], source, destination):
            completed = {**ctx.request["coldTransfer"], "catalogSwitched": True, "reconciled": True}
            # Retirement is external I/O and happens only after releasing SQL authority.
            reconciled = completed
        else:
            reconciled = None
        if reconciled is None:
            if (cluster.management != "managed" or cluster.profile != "single"
                    or len(nodes) != 1 or nodes[0] != source
                    or cluster.kind not in ("postgresql", "kv", "s3")):
                raise DomainError("conflict", "Cold migration requires an unchanged managed single node")
            connections = [row for row in records.catalog.all("connections")
                           if row.clusterId == cluster.id]
            admin = next((row for row in connections if row.id == cluster.adminConnectionId), None)
            if admin is None or any(row.host != source.address or row.fallbackHosts
                                    or row.sentinelHosts for row in connections):
                raise DomainError("conflict", "Cluster connections do not match a single source")
            baseline = {"cluster": cluster.model_dump(mode="json"),
                        "node": source.model_dump(mode="json"),
                        "connections": {row.id: row.model_dump(mode="json") for row in connections}}
    if reconciled is not None:
        return retire_source(provisioner, ctx, source, destination, reconciled)
    saved = ctx.request.setdefault("coldCatalog", baseline)
    if saved != baseline:
        raise DomainError("revision_mismatch", "Data catalog changed since cold migration")
    ctx.save()
    proof = transfer_volume(provisioner.agents, source, destination, ctx,
                            max_bytes=destination.diskBytes)
    credential = json.loads(provisioner.secret(admin.credentialRef))
    bundle = provisioner.bundles.render(cluster, destination, [destination], credential)
    composition = json.loads(bundle["files"]["compose.json"])
    service_images = proof.get("serviceImages", {})
    if set(composition["services"]) != set(service_images):
        raise DomainError("conflict", "Destination services differ from source image proof")
    for name, service in composition["services"].items():
        service["image"] = service_images[name]
        service.pop("build", None)
        service["pull_policy"] = "never"
    bundle["files"]["compose.json"] = json.dumps(composition)
    provisioner.agents.call(destination, "apply", bundle, ctx, "cold-target-apply")
    actual = provisioner.agents.call(destination, "cold-volume-images", {}, ctx,
                                     "cold-target-images", feature="cold-data-volume-v1")
    if sorted(actual["images"]) != sorted(proof["archive"]["images"]):
        provisioner.agents.call(destination, "stop", {}, ctx, "cold-target-wrong-image-stop")
        raise DomainError("conflict", "Cold destination engine image differs from source")
    target_admin = admin.model_copy(update={
        "host": destination.address,
        "port": destination.port + (3 if cluster.kind == "s3" else 0),
    })
    deadline = time.monotonic() + 180
    while True:
        ctx.check()
        health = provisioner.health.inspect(cluster, [destination], target_admin,
                                            provisioner.secret(admin.credentialRef))
        if health.get("healthy") is True:
            break
        if time.monotonic() >= deadline:
            raise DomainError("unavailable", "Cold migration destination is not ready")
        time.sleep(1)
    # Paused clusters remain paused after verification. Source never restarts here.
    stopped = cluster.phase == "stopped"
    if stopped:
        provisioner.agents.call(destination, "stop", {}, ctx, "cold-target-retain-stopped")
    with ctx.transaction() as records:
        current = records.catalog.one("clusters", cluster.id)
        authorize(records, current)
        current_nodes = [node for node in records.all("nodes") if node.clusterId == cluster.id]
        current_connections = [row for row in records.catalog.all("connections")
                               if row.clusterId == cluster.id]
        current_proof = {"cluster": current.model_dump(mode="json"),
                         "node": current_nodes[0].model_dump(mode="json") if len(current_nodes) == 1 else None,
                         "connections": {row.id: row.model_dump(mode="json") for row in current_connections}}
        if current_proof != saved:
            raise DomainError("revision_mismatch", "Cold migration catalog cutover lost CAS")
        records.save("nodes", destination.model_copy(update={
            "revision": source.revision + 1, "updatedAt": now(),
            "state": "stopped" if stopped else "running",
        }))
        for connection in connections:
            records.catalog.save("connections", connection.model_copy(update={
                "revision": connection.revision + 1, "updatedAt": now(),
                "host": destination.address,
                "port": destination.port + (connection.port - source.port),
            }))
        next_cluster = current.model_copy(update={"revision": current.revision + 1, "updatedAt": now()})
        rebase_paused_consumers(records, current, next_cluster, ctx, source, destination)
        records.catalog.save("clusters", next_cluster)
    proof["catalogSwitched"] = True
    ctx.request["coldTransfer"] = proof
    ctx.save()
    return retire_source(provisioner, ctx, source, destination, proof)


def cutover_matches(saved, cluster, nodes, connections, source, destination):
    """Recover a committed CAS after crash without replaying source-side effects."""
    def stable(value):
        return {key: item for key, item in value.items() if key != "updatedAt"}
    expected_cluster = dict(saved["cluster"])
    expected_cluster["revision"] += 1
    if stable(cluster.model_dump(mode="json")) != stable(expected_cluster):
        return False
    if len(nodes) != 1:
        return False
    expected_node = destination.model_dump(mode="json")
    expected_node.update(revision=source.revision + 1,
                         state="stopped" if saved["cluster"]["phase"] == "stopped" else "running")
    if stable(nodes[0].model_dump(mode="json")) != stable(expected_node):
        return False
    expected_connections = {}
    for identity, original in saved["connections"].items():
        value = dict(original)
        value.update(revision=value["revision"] + 1, host=destination.address,
                     port=destination.port + (value["port"] - source.port))
        expected_connections[identity] = stable(value)
    return {row.id: stable(row.model_dump(mode="json")) for row in connections} == expected_connections


def rebase_paused_consumers(records, old_cluster, new_cluster, ctx, source, destination):
    """Change only paused data ownership proofs under the same catalog CAS."""
    from sqlalchemy import select
    from platform_backend.modules.delivery.repository import environments, Records
    from platform_backend.infrastructure.delivery.suspension_data import SuspensionData
    from types import SimpleNamespace
    checker = SuspensionData.__new__(SuspensionData)
    changes = []
    for raw in records.connection.scalars(select(environments.c.payload)):
        environment = json.loads(raw)
        paused = environment.get("suspended")
        if not paused:
            continue
        recipe = paused.get("data", {})
        entries = [item for item in recipe.get("clusters", []) if item["id"] == old_cluster.id]
        if not entries:
            continue
        if len(entries) != 1 or environment.get("operationId"):
            raise DomainError("conflict", "Paused consumer has an unresolved operation")
        app = SimpleNamespace(id=recipe["applicationId"], projectId=recipe["projectId"])
        env = SimpleNamespace(id=environment["id"])
        current = checker._entry(records, old_cluster, app, env, require_backup=False)
        entry = entries[0]
        if current["ownership"] != entry["ownership"] or current["stop"] != entry["stop"]:
            raise DomainError("revision_mismatch", "Paused consumer ownership changed before migration")
        replacement = checker._entry(records, new_cluster, app, env, require_backup=False)
        entry.update(revision=new_cluster.revision, ownership=replacement["ownership"])
        paused.setdefault("migrationDataReceipts", []).append({
            "parentId": ctx.request["migrationInput"]["migrationId"],
            "nodeHash": ctx.request["migrationInput"]["nodeHash"],
            "clusterId": old_cluster.id,
            "connectionEndpoints": [
                {"connectionId": connection_id,
                 "old": {"host": connection["host"], "port": connection["port"]},
                 "new": {"host": destination.address,
                         "port": destination.port + connection["port"] - source.port}}
                for connection_id, connection in sorted(ctx.request["coldCatalog"]["connections"].items())
            ],

        })
        changes.append(environment)
    for environment in changes:
        Records(records.connection).save_environment(environment)
        records.catalog.event(ctx.job.get("actorId", "service:control"), environment["id"],
                              "migration.paused-data-proof", ctx.job["id"])


def retire_source(provisioner, ctx, source, destination, proof):
    if not proof.get("catalogSwitched"):
        raise DomainError("conflict", "Cannot retire data source before catalog cutover")
    if not proof.get("sourceContainers"):
        raise DomainError("conflict", "Source retirement lacks original container identity proof")
    from platform_backend.modules.data.models import Cluster, Connection
    baseline = ctx.request["coldCatalog"]
    cluster = Cluster.model_validate(baseline["cluster"])
    if cluster.phase == "stopped":
        target_proof = provisioner.agents.call(destination, "cold-volume-status", {}, ctx,
            "cold-target-retire-proof", feature="cold-data-volume-v1")
        if sorted(target_proof["images"]) != sorted(proof["archive"]["images"]):
            raise DomainError("conflict", "Stopped destination image proof changed")
    else:
        admin = Connection.model_validate(baseline["connections"][cluster.adminConnectionId])
        admin = admin.model_copy(update={"host": destination.address,
            "port": destination.port + admin.port - source.port})
        if provisioner.health.inspect(cluster, [destination], admin,
                provisioner.secret(admin.credentialRef)).get("healthy") is not True:
            raise DomainError("unavailable", "Destination must be healthy before source retirement")
    provisioner.agents.call(source, "cold-volume-retire", {"containers": proof["sourceContainers"]},
                            ctx, "cold-source-retire", feature="cold-data-volume-v1")
    proof["sourceRetired"] = True
    ctx.request["coldTransfer"] = proof
    ctx.save()
    return proof
