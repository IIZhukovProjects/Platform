"""Backup migration over real SQL and opaque native chunk storage."""

import base64
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace
import pytest
from sqlalchemy import insert, select
from agent.src.tasks.data.backups import BackupStorage, Chunk, Manifest
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.vps.repository import hosts
from platform_backend.modules.data.repository import infrastructure_repository, now
from platform_backend.modules.data.models import BackupTarget
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps.migration_backups import BackupRepositoryMigration
from platform_backend.common.errors import DomainError

ADMIN = Principal("admin", True)


@pytest.fixture
def scenario(store, tmp_path, monkeypatch):
    monkeypatch.setattr("platform_backend.modules.vps.migration_backups.require_parent", lambda *a: {})
    with store.engine.begin() as connection:
        host = dict(connection.execute(select(hosts).where(hosts.c.id == "vps_one")).mappings().one())
        host.update(id="vps_two", name="two", mesh_ip="10.77.0.2")
        connection.execute(insert(hosts).values(**host))
    repository = infrastructure_repository(store.engine)
    target = BackupTarget(id="target", revision=1, createdAt=now(), updatedAt=now(),
                          name="repository", vpsId="vps_one", directory="archives")
    with repository.transaction() as records:
        records.save("targets", target, new=True)
    stores = {host: BackupStorage(tmp_path / host) for host in ("vps_one", "vps_two")}
    blocks = [b"opaque-encrypted\x00\xff" + bytes([i]) for i in range(20)]
    chunks = [{"index": i, "size": len(block), "sha256": hashlib.sha256(block).hexdigest()}
              for i, block in enumerate(blocks)]
    class Agents:
        reads = []
        def upload(self, node, storage, index, block):
            stores[node.vpsId].put(node.directory, storage, index, Chunk(contentBase64=base64.b64encode(block).decode(),
                sha256=hashlib.sha256(block).hexdigest()))
        def publish(self, node, storage, manifest):
            stores[node.vpsId].publish(node.directory, storage, Manifest(chunks=manifest))
        def read(self, node, storage, index):
            self.reads.append((node.vpsId, index))
            return (stores[node.vpsId].path(node.directory, storage) / str(index)).read_bytes()
        def repository_inventory(self, node):
            directory = stores[node.vpsId].root / node.directory
            published, incomplete = [], []
            for path in sorted(directory.iterdir()) if directory.exists() else []:
                marker = path / "manifest.json"
                if marker.is_file():
                    published.append({"storageId": path.name, "chunks": json.loads(marker.read_text())["chunks"]})
                else:
                    incomplete.append(path.name)
            return {"version": 1, "artifacts": published, "incomplete": incomplete}
    agents = Agents()
    for i, block in enumerate(blocks):
        agents.upload(target, "unindexed", i, block)
    agents.publish(target, "unindexed", chunks)
    checkpoints = []
    provider = BackupRepositoryMigration(SimpleNamespace(store=store, repository=repository),
                                        lambda parent: checkpoints.append(deepcopy(parent)))
    provider.agents = agents
    item = {"payload": {"target": target.model_dump(mode="json")}}
    assert provider.preflight(ADMIN, item, {"id": "vps_one"}, {"id": "vps_two"}) == []
    parent = {"id": "parent", "sourceVpsId": "vps_one", "targetVpsId": "vps_two", "steps": [{}]}
    return SimpleNamespace(provider=provider, item=item, parent=parent, stores=stores, repo=repository,
                           checkpoints=checkpoints, blocks=blocks)


def advance(value):
    reads = len(value.provider.agents.reads)
    result = value.provider.advance(ADMIN, value.item, value.parent, value.parent["steps"][0])
    assert len(value.provider.agents.reads) - reads <= 16
    return result


def finish(value):
    for _ in range(20):
        if advance(value):
            return
    pytest.fail("Backup adoption did not finish")


def test_unindexed_opaque_data_identity_source_preserved_and_bounded_recovery(scenario):
    finish(scenario)
    with scenario.repo.transaction() as records:
        assert records.one("targets", "target").vpsId == "vps_two"
        assert records.one("targets", "target").id == "target"
    for i, block in enumerate(scenario.blocks):
        for host in ("vps_one", "vps_two"):
            assert (scenario.stores[host].path("archives", "unindexed") / str(i)).read_bytes() == block
    assert not advance(scenario)
    assert advance(scenario)


def test_publish_crash_retry_uses_persisted_cursor_and_preserves_source(scenario):
    original = scenario.provider.agents.publish
    def crash(*args):
        original(*args)
        raise RuntimeError("crash after publish")
    scenario.provider.agents.publish = crash
    with pytest.raises(RuntimeError):
        for _ in range(5):
            advance(scenario)
    scenario.parent = deepcopy(scenario.checkpoints[-1])
    scenario.provider.agents.publish = original
    finish(scenario)
    assert scenario.stores["vps_one"].path("archives", "unindexed").is_dir()


def test_adopted_recovery_rehashes_actual_missing_chunk(scenario):
    finish(scenario)
    (scenario.stores["vps_two"].path("archives", "unindexed") / "0").unlink()
    with pytest.raises((DomainError, OSError)):
        advance(scenario)


def test_cas_refuses_changed_target_without_deleting_source(scenario):
    with scenario.repo.transaction() as records:
        current = records.one("targets", "target")
        records.save("targets", current.model_copy(update={"revision": 2}))
    with pytest.raises(DomainError, match="changed"):
        advance(scenario)
    assert scenario.stores["vps_one"].path("archives", "unindexed").is_dir()


def test_retry_generation_restarts_completed_adoption_verification(scenario):
    finish(scenario)
    assert not advance(scenario)
    assert advance(scenario)
    scenario.parent["retryGeneration"] = 1
    (scenario.stores["vps_two"].path("archives", "unindexed") / "0").write_bytes(b"corrupt")
    with pytest.raises(DomainError, match="checksum"):
        advance(scenario)


def test_catalog_artifact_keeps_original_id_key_and_copy_reference(scenario):
    from platform_backend.modules.data.models import BackupArtifact, Cluster
    timestamp = now()
    cluster = Cluster(id="cluster", revision=1, createdAt=timestamp, updatedAt=timestamp,
                      name="cluster", kind="postgresql", engine="postgresql", management="managed", phase="ready")
    artifact = BackupArtifact(id="artifact", revision=1, createdAt=timestamp, updatedAt=timestamp,
        clusterId=cluster.id, sourceJobId="job", keyRef="retained-key-ref", status="ready", consistency="consistent",
        copies={"target": "verified"}, manifest={"storageId": "unindexed", "chunks": scenario.item["payload"]["nativeArtifacts"][0]["chunks"]})
    with scenario.repo.transaction() as records:
        records.catalog.save("clusters", cluster, new=True)
        records.save("backups", artifact, new=True)
    assert scenario.provider.preflight(ADMIN, scenario.item, {"id": "vps_one"}, {"id": "vps_two"}) == []
    finish(scenario)
    with scenario.repo.transaction() as records:
        assert records.one("backups", artifact.id) == artifact
        assert records.one("targets", "target").revision == 2


def test_incomplete_native_artifact_blocks_planning_without_touching_source(scenario):
    (scenario.stores["vps_one"].root / "archives" / "unfinished").mkdir()
    assert scenario.provider.preflight(ADMIN, scenario.item, {"id": "vps_one"}, {"id": "vps_two"})
    assert scenario.stores["vps_one"].path("archives", "unindexed").is_dir()


def test_lost_lease_immediately_before_adoption_keeps_catalog_on_source(scenario, monkeypatch):
    from platform_backend.infrastructure.execution import LeaseLost
    def guard(connection=None):
        if connection is not None:
            raise LeaseLost("lost before adoption")
    monkeypatch.setattr("platform_backend.modules.vps.migration_backups.execution_checkpoint", guard)
    with pytest.raises(LeaseLost):
        finish(scenario)
    with scenario.repo.transaction() as records:
        assert records.one("targets", "target").vpsId == "vps_one"
    assert scenario.stores["vps_one"].path("archives", "unindexed").is_dir()


def test_crash_after_complete_verification_checkpoint_still_rehashes_on_reentry(scenario):
    finish(scenario)
    assert not advance(scenario)
    assert advance(scenario)
    # The cursor completion was persisted but caller's terminal step receipt can
    # be missing after a crash. Never turn that cursor into an integrity bypass.
    (scenario.stores["vps_two"].path("archives", "unindexed") / "0").write_bytes(b"corrupt")
    with pytest.raises(DomainError, match="checksum"):
        advance(scenario)
