"""Checkpointed offline bytes transfer. Catalog switch remains a separate CAS.

The calling migration owns source writer fencing and both source/target node
reservations. This helper never changes node/resource/grant identities or starts
containers. Archives on source remain available for recovery.
"""

import hashlib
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
    if "archive" not in proof:
        agents.call(source, "stop", {}, ctx, "cold-source-stop")
        status = agents.call(source, "cold-volume-status", {}, ctx, "cold-source-proof",
                             feature="cold-data-volume-v1")
        archive = agents.call(source, "cold-volume-export", {
            "snapshotId": snapshot, "expectedImages": status["images"],
        }, ctx, "cold-source-export", feature="cold-data-volume-v1")
        proof["archive"] = archive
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
