"""Real AES-GCM and artifact storage, with explicit simulated source snapshots."""

import base64
from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4
import pytest
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.data.models import (
    BackupPolicy,
    NodeAssignment,
    BackupTarget,
)
from platform_backend.modules.data.repository import (
    DataRepository,
    infrastructure_repository,
    now,
)
from platform_backend.modules.data.service import DataService, InfrastructureService
from platform_backend.modules.secrets.repository import SecretRepository
from platform_backend.modules.secrets.service import SecretService
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.identity.service import Principal
from platform_backend.infrastructure.data.backups import BackupManager
from agent.src.tasks.backup_storage import BackupStorage, Chunk, Manifest
from platform_backend.common.errors import DomainError

ADMIN = Principal("admin", True)


class Agents:
    def __init__(self, root):
        self.storage = BackupStorage(root)
        self.restored = []

    def upload(self, target, backup, index, data, restore=False):
        folder = "restore" if restore else target.directory
        self.storage.put(
            folder,
            backup,
            index,
            Chunk(
                contentBase64=base64.b64encode(data).decode(),
                sha256=hashlib.sha256(data).hexdigest(),
            ),
        )

    def publish(self, target, backup, chunks, restore=False):
        self.storage.publish(
            "restore" if restore else target.directory, backup, Manifest(chunks=chunks)
        )

    def export(self, *args):
        yield b"consistent-source-snapshot" * 1000

    def call(self, node, action, payload, ctx, step):
        return {"snapshotId": payload.get("snapshotId")}

    def read(self, target, backup, index):
        return (self.storage.path(target.directory, backup) / str(index)).read_bytes()

    def remove(self, target, backup):
        import shutil

        shutil.rmtree(self.storage.path(target.directory, backup))


@pytest.fixture
def setup(store, tmp_path):
    data = DataService(
        DataRepository(store.engine), store.encrypt, store.decrypt, lambda *args: None
    )
    service = InfrastructureService(
        infrastructure_repository(store.engine), data, store
    )
    cluster = data.create_cluster(
        ADMIN,
        {
            "name": "PG",
            "kind": "postgresql",
            "engine": "postgresql",
            "management": "managed",
            "bindings": [],
        },
    )
    timestamp = now()
    target = BackupTarget(
        id="target",
        revision=1,
        createdAt=timestamp,
        updatedAt=timestamp,
        name="Backup",
        vpsId="vps_one",
        directory="main",
    )
    node = NodeAssignment(
        id="node",
        revision=1,
        createdAt=timestamp,
        updatedAt=timestamp,
        clusterId=cluster.id,
        vpsId="vps_one",
        address="10.77.0.1",
        instanceId="instance",
        zone="test",
        port=28000,
        cpu=1,
        memoryBytes=1024**3,
        diskBytes=10 * 1024**3,
    )
    policy = BackupPolicy(
        id="policy",
        revision=1,
        createdAt=timestamp,
        updatedAt=timestamp,
        clusterId=cluster.id,
        keepLast=2,
        targetIds=[target.id],
        nextRunAt=timestamp,
    )
    with service.repository.transaction() as records:
        records.save("targets", target, new=True)
        records.save("policies", policy, new=True)
    secrets = SecretService(
        SecretRepository(store.engine),
        ProjectRepository(store.engine),
        EncryptedSecretStorage(store.config, store.cipher),
    )
    credential = secrets.create(ADMIN, "Admin", "", [], "test-credential")
    agents = Agents(tmp_path / "target-storage")
    provisioner = SimpleNamespace(
        repository=service.repository,
        secrets=secrets,
        agents=agents,
        context=lambda ctx: (cluster, [node]),
        secret=lambda id: secrets.reveal(ADMIN, id)["value"],
        _administration=lambda cluster: (
            SimpleNamespace(credentialRef=credential.id),
            "test-credential",
        ),
    )
    manager = BackupManager(provisioner, "10.77.0.0/16")

    def context():
        return SimpleNamespace(
            service=service,
            job={"id": "job_" + uuid4().hex, "fence": 1},
            request={},
            save=lambda: None,
            check=lambda: None,
            transaction=service.repository.transaction,
        )

    return manager, service, target, context, agents


def test_backup_encryption_decryption_and_retention(setup):
    manager, service, target, context, agents = setup
    for _ in range(4):
        manager.backup(context())
    with service.repository.transaction() as records:
        backups = records.all("backups")
    assert len(backups) == 4
    verified = [b for b in backups if b.copies[target.id] == "verified"]
    assert len(verified) == 2
    artifact = verified[-1]
    data = b"".join(manager.decrypted(artifact, target))
    assert data == b"consistent-source-snapshot" * 1000
    raw = agents.read(target, artifact.manifest["storageId"], 0)
    assert b"consistent-source-snapshot" not in raw
    path = agents.storage.path(target.directory, artifact.manifest["storageId"]) / "0"
    path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(DomainError, match="checksum"):
        list(manager.decrypted(artifact, target))


def test_failed_backup_preserves_previous_verified_copies(setup, monkeypatch):
    manager, service, target, context, agents = setup
    manager.backup(context())
    monkeypatch.setattr(
        agents,
        "upload",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("unavailable")),
    )
    with pytest.raises(DomainError):
        manager.backup(context())
    with service.repository.transaction() as records:
        backups = records.all("backups")
    assert sum(b.status == "ready" for b in backups) == 1
    assert sum(b.status == "failed" for b in backups) == 1
    ready = next(b for b in backups if b.status == "ready")
    assert b"".join(manager.decrypted(ready, target))
