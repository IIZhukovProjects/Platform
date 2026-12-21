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
from agent.src.tasks.data.backups import BackupStorage, Chunk, Manifest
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


@pytest.mark.parametrize(
    ("kind", "engine", "resource_kind"),
    [
        ("s3", "garage", "s3-bucket"),
        ("kv", "valkey", "kv-namespace"),
    ],
)
def test_resume_replays_only_the_pinned_vps_archive_before_marking_ready(
    setup, monkeypatch, kind, engine, resource_kind
):
    from sqlalchemy import insert
    from platform_backend.modules.data.catalog import Connection, Resource
    from platform_backend.modules.delivery.repository import environments

    manager, service, target, context, _agents = setup
    original, nodes = manager.provisioner.context(None)
    cluster = original.model_copy(
        update={"kind": kind, "engine": engine, "phase": "ready"}
    )
    timestamp = now()
    resource = Resource(
        id="dr_saved",
        revision=1,
        createdAt=timestamp,
        updatedAt=timestamp,
        clusterId=cluster.id,
        kind=resource_kind,
        name="saved",
        writeConnectionId="dc_saved",
    )
    with service.repository.transaction() as records:
        if kind == "kv":
            connection = Connection(
                id="dc_saved",
                revision=1,
                createdAt=timestamp,
                updatedAt=timestamp,
                name="KV administration",
                clusterId=cluster.id,
                purpose="administration",
                host="localhost",
                port=6379,
                database="0",
                credentialRef=manager.provisioner._administration(cluster)[0].credentialRef,
            )
            records.catalog.save("connections", connection, new=True)
            cluster = cluster.model_copy(update={"adminConnectionId": connection.id})
        records.catalog.save("clusters", cluster)
        records.catalog.save("resources", resource, new=True)
    manager.provisioner.context = lambda ctx: (cluster, nodes)
    payload = b"saved archive bytes"
    monkeypatch.setattr(
        manager, "_s3_archive", lambda _cluster, writer, ctx: writer.write(payload)
    )
    monkeypatch.setattr(
        manager.logical_kv,
        "archive",
        lambda resources, get, writer, ctx: writer.write(payload),
    )
    backup = context()
    if kind == "kv":
        backup.request["suspensionLogicalKv"] = True
    manager.backup(backup)
    artifact_id = backup.request["backupId"]
    with service.repository.transaction() as records:
        records.catalog.save(
            "clusters", cluster.model_copy(update={"phase": "stopped"})
        )
        records.connection.execute(
            insert(environments).values(
                id="env",
                payload=json.dumps(
                    {
                        "id": "env",
                        "operationId": "resume",
                        "suspended": {
                            "id": "pause",
                            "phase": "resuming",
                            "data": {
                                "clusters": [
                                    {
                                        "id": cluster.id,
                                        "restoreBackup": True,
                                        "stop": True,
                                        "backupTargetIds": [target.id],
                                    }
                                ]
                            },
                            "dataJobs": {"backup/" + cluster.id: backup.job["id"]},
                            "dataBackups": {cluster.id: artifact_id},
                        },
                    }
                ),
            )
        )
    restored = []

    def start(ctx, *, before_ready):
        with ctx.transaction() as records:
            assert records.catalog.one("clusters", cluster.id).phase == "stopped"
        before_ready()
        assert restored == [payload]
        with ctx.transaction() as records:
            records.catalog.save(
                "clusters", cluster.model_copy(update={"phase": "ready"})
            )

    def s3_replay(ctx, artifact, destinations, resources):
        assert resources == {"saved": resource.id}
        restored.append(b"".join(manager.decrypted_available(artifact, destinations)))

    manager.provisioner.start = start
    monkeypatch.setattr(manager, "_restore_s3", s3_replay)
    monkeypatch.setattr(
        manager.logical_kv,
        "restore_archive",
        lambda reader, get, ctx: restored.append(reader.read()),
    )
    resume = context()
    resume.job["clusterId"] = cluster.id
    resume.request["suspensionRestore"] = {
        "backupId": "wrong",
        "environmentId": "env",
        "suspensionId": "pause",
        "operationId": "resume",
    }
    with pytest.raises(DomainError, match="no longer owns"):
        manager.start_from_suspension(resume)
    assert not restored
    resume.request["suspensionRestore"]["backupId"] = artifact_id
    manager.start_from_suspension(resume)
    manager.start_from_suspension(resume)
    assert restored == [payload]
