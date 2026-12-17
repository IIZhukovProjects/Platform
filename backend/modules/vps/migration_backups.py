"""Move immutable encrypted backup chunks, preserving target and artifact IDs."""

import hashlib
from types import SimpleNamespace

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import checkpoint as execution_checkpoint
from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.modules.data.repository import now
from .migration_authority import require_parent


def artifacts(records, target_id):
    result = []
    for artifact in records.all("backups"):
        if artifact.copies.get(target_id) in ("ready", "verified"):
            value = artifact.model_dump(mode="json")
            result.append(
                {
                    "id": artifact.id,
                    "clusterId": artifact.clusterId,
                    "manifest": value["manifest"],
                }
            )
    return sorted(result, key=lambda value: value["id"])


class BackupRepositoryMigration:
    def __init__(self, infrastructure, checkpoint=None):
        self.infra = infrastructure
        self.store = infrastructure.store
        self.agents = AgentTasks(self.store)
        self.checkpoint = checkpoint

    def preflight(self, actor, item, source, target):
        actor.require("data.backup-target.manage")
        with self.infra.repository.transaction() as records:
            actual = records.one("targets", item["payload"]["target"]["id"])
            if (
                actual.kind != "vps"
                or actual.vpsId != source["id"]
                or actual.status != "active"
            ):
                return ["Backup repository placement changed"]
            values = artifacts(records, actual.id)
            for artifact in values:
                if not artifact["manifest"].get("storageId") or not artifact[
                    "manifest"
                ].get("chunks"):
                    return ["A ready backup has an incomplete immutable manifest"]
            item["payload"]["artifacts"] = values
        try:
            native = self.agents.repository_inventory(actual)
        except Exception:
            return [
                "Upgrade the agent or restore access to the backup repository inventory"
            ]
        if native["incomplete"]:
            return [
                "Reconcile unfinished backup artifacts before moving this repository"
            ]
        indexed = {value["storageId"]: value["chunks"] for value in native["artifacts"]}
        if any(
            indexed.get(value["manifest"]["storageId"]) != value["manifest"]["chunks"]
            for value in values
        ):
            return ["A catalog backup differs from its native repository manifest"]
        item["payload"]["nativeArtifacts"] = native["artifacts"]
        size = sum(
            chunk["size"] for value in native["artifacts"] for chunk in value["chunks"]
        )
        item["payload"]["reservation"] = {
            "cpu": 0.1,
            "memory": 8 * 1024**2,
            "disk": size + 64 * 1024**2,
        }
        return []

    def advance(self, actor, item, parent, step):
        actor.require("data.backup-target.manage")
        if self.checkpoint is None:
            raise DomainError("conflict", "Backup migration checkpoint is unavailable")
        expected = item["payload"]["target"]
        with self.infra.repository.transaction() as records:
            require_parent(
                records.connection,
                parent["id"],
                parent["sourceVpsId"],
                parent["targetVpsId"],
            )
            actual = records.one("targets", expected["id"])
            if (
                actual.vpsId == parent["targetVpsId"]
                and actual.revision == expected["revision"] + 1
            ):
                previous = {
                    key: value
                    for key, value in expected.items()
                    if key not in ("revision", "updatedAt", "vpsId")
                }
                adopted = {
                    key: value
                    for key, value in actual.model_dump(mode="json").items()
                    if key not in ("revision", "updatedAt", "vpsId")
                }
                complete = {
                    value["storageId"] for value in item["payload"]["nativeArtifacts"]
                }
                if (
                    previous != adopted
                    or set(step.get("copiedArtifacts", [])) != complete
                ):
                    raise DomainError(
                        "conflict", "Repository adoption lacks completed copy receipts"
                    )
                adopted_target = actual
            else:
                adopted_target = None
            if adopted_target is not None:
                expected_native = item["payload"]["nativeArtifacts"]
            elif (
                actual.model_dump(mode="json") != expected
                or artifacts(records, actual.id) != item["payload"]["artifacts"]
            ):
                raise DomainError(
                    "revision_mismatch",
                    "Backup repository or manifests changed during migration",
                )
        if adopted_target is not None:
            native = self.agents.repository_inventory(adopted_target)
            if (
                any(value not in native["artifacts"] for value in expected_native)
                or native["incomplete"]
            ):
                raise DomainError(
                    "conflict", "Adopted repository contents are not verified"
                )
            return self.verify_chunks(
                adopted_target, expected_native, parent, step, "adoptionVerification"
            )
        source = SimpleNamespace(
            vpsId=parent["sourceVpsId"], directory=actual.directory
        )
        target = SimpleNamespace(
            vpsId=parent["targetVpsId"], directory=actual.directory
        )
        completed = step.setdefault("copiedArtifacts", [])
        pending = next(
            (
                value
                for value in item["payload"]["nativeArtifacts"]
                if value["storageId"] not in completed
            ),
            None,
        )
        if pending:
            manifest = pending
            storage = manifest["storageId"]
            cursor = step.setdefault("copyCursor", {"artifact": storage, "index": 0})
            if cursor["artifact"] != storage:
                raise DomainError(
                    "conflict", "Backup copy checkpoint belongs to another artifact"
                )
            for index in range(
                cursor["index"], min(len(manifest["chunks"]), cursor["index"] + 16)
            ):
                entry = manifest["chunks"][index]
                execution_checkpoint()
                block = self.agents.read(source, storage, index)
                if (
                    len(block) != entry["size"]
                    or hashlib.sha256(block).hexdigest() != entry["sha256"]
                ):
                    raise DomainError(
                        "conflict", "Source backup chunk checksum mismatch"
                    )
                execution_checkpoint()
                self.agents.upload(target, storage, index, block)
                cursor["index"] = index + 1
                self.checkpoint(parent)
            if cursor["index"] < len(manifest["chunks"]):
                return False
            if step.get("publishedArtifact") != storage:
                execution_checkpoint()
                self.agents.publish(target, storage, manifest["chunks"])
                step["publishedArtifact"] = storage
                self.checkpoint(parent)
                return False
            if not self.verify_chunks(
                target, [manifest], parent, step, "copyVerification"
            ):
                return False
            completed.append(storage)
            step.pop("copyCursor")
            step.pop("copyVerification", None)
            step.pop("publishedArtifact", None)
            self.checkpoint(parent)
            return False
        if not self.verify_chunks(
            target,
            item["payload"]["nativeArtifacts"],
            parent,
            step,
            "cutoverVerification",
        ):
            return False
        execution_checkpoint()
        fresh_native = self.agents.repository_inventory(source)
        if (
            fresh_native["artifacts"] != item["payload"]["nativeArtifacts"]
            or fresh_native["incomplete"]
        ):
            raise DomainError(
                "revision_mismatch", "Source repository changed before cutover"
            )
        with self.infra.repository.transaction() as records:
            require_parent(
                records.connection,
                parent["id"],
                parent["sourceVpsId"],
                parent["targetVpsId"],
            )
            current = records.one("targets", expected["id"])
            if (
                current.model_dump(mode="json") != expected
                or artifacts(records, current.id) != item["payload"]["artifacts"]
            ):
                raise DomainError(
                    "revision_mismatch", "Backup repository cutover lost CAS"
                )
            execution_checkpoint(records.connection)
            records.save(
                "targets",
                current.model_copy(
                    update={
                        "revision": current.revision + 1,
                        "updatedAt": now(),
                        "vpsId": parent["targetVpsId"],
                    }
                ),
            )
            records.catalog.event(
                actor.user_id, current.id, "backup.repository.relocated", parent["id"]
            )
        return True

    def verify_chunks(self, target, manifests, parent, step, key):
        """Rehash actual bytes, at most 16 chunks per tick, with durable cursors."""
        generation = parent.get("retryGeneration", 0)
        cursor = step.get(key)
        if (
            cursor is None
            or cursor.get("generation") != generation
            or cursor.get("artifact", 0) >= len(manifests)
        ):
            cursor = {"generation": generation, "artifact": 0, "index": 0}
            step[key] = cursor
            self.checkpoint(parent)
        budget = 16
        while cursor["artifact"] < len(manifests):
            manifest = manifests[cursor["artifact"]]
            while cursor["index"] < len(manifest["chunks"]):
                if budget == 0:
                    return False
                execution_checkpoint()
                index = cursor["index"]
                entry = manifest["chunks"][index]
                block = self.agents.read(target, manifest["storageId"], index)
                if (
                    len(block) != entry["size"]
                    or hashlib.sha256(block).hexdigest() != entry["sha256"]
                ):
                    raise DomainError(
                        "conflict", "Destination backup chunk checksum mismatch"
                    )
                cursor["index"] += 1
                budget -= 1
                self.checkpoint(parent)
            cursor.update(artifact=cursor["artifact"] + 1, index=0)
            self.checkpoint(parent)
        return True
