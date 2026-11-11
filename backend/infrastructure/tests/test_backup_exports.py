"""Real S3 HTTP destination and the existing encrypted backup/retention pipeline."""

import json
from uuid import uuid4

import pytest
from platform_backend.api.tests.support import store as store  # noqa: PLC0414
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.tests.test_native_data import (
    s3_service as s3_service,  # noqa: PLC0414
)
from platform_backend.modules.data.tests.test_backup_flow import setup as setup  # noqa: PLC0414
from platform_backend.modules.identity.service import Principal

ADMIN = Principal("admin", True)


def destination(service, secrets, port):
    data = service.data
    data.authorize_secret = secrets.authorize_reference
    cluster = data.create_cluster(
        ADMIN,
        {
            "name": "S3 repository",
            "kind": "s3",
            "engine": "s3-compatible",
            "management": "external",
            "bindings": [],
        },
    )
    secret = secrets.create(
        ADMIN,
        "S3 key",
        "",
        [],
        json.dumps({"accessKeyId": "test-access", "secretAccessKey": "test-secret"}),
    )
    connection = data.create_connection(
        ADMIN,
        {
            "clusterId": cluster.id,
            "name": "Repository writer",
            "purpose": "browsing-write",
            "host": "127.0.0.1",
            "port": port,
            "database": "backups",
            "tlsMode": "disable",
            "credentialRef": secret.id,
            "region": "us-east-1",
        },
    )
    resource = data.create_resource(
        ADMIN,
        cluster.id,
        {
            "kind": "s3-bucket",
            "name": "backups",
            "readConnectionId": None,
            "writeConnectionId": connection.id,
            "bindings": [],
        },
    )
    target = service.target(
        ADMIN,
        {
            "kind": "s3",
            "name": "Repository",
            "resourceId": resource.id,
            "vpsId": None,
            "directory": "default",
            "prefix": "platform",
        },
    )
    return cluster, resource, target


def test_encrypted_backup_export_restore_retention_s3(setup, s3_service):
    manager, service, vps_target, context, _agents = setup
    cluster, resource, target = destination(service, manager.secrets, s3_service)
    backend = manager.storage.backends["s3"]
    backend.browser = manager.s3 = __import__(
        "platform_backend.infrastructure.data.s3", fromlist=["S3Browser"]
    ).S3Browser("127.0.0.0/8")
    with backend.client(target) as (client, bucket):
        client.create_bucket(Bucket=bucket)
    original = context()
    source, _ = manager.provisioner.context(original)
    service.set_policy(
        ADMIN,
        source.id,
        {
            "enabled": True,
            "hour": 3,
            "timezone": "UTC",
            "keepLast": 2,
            "targetIds": [vps_target.id, target.id],
        },
    )
    for _ in range(3):
        manager.backup(context())
    with service.repository.transaction() as records:
        backups = sorted(records.all("backups"), key=lambda b: b.createdAt)
    assert len(backups) == 3 and backups[0].status == "expired"
    assert all(
        b.copies[target.id] == "verified" and b.copies[vps_target.id] == "verified"
        for b in backups[1:]
    )
    artifact = backups[-1]
    assert b"consistent-source-snapshot" not in backend.read(
        target, artifact.manifest["storageId"], 0
    )
    assert b"snapshot" in b"".join(manager.decrypted(artifact, target))
    # A published chunk cannot be overwritten; identical retries succeed.
    data = backend.read(target, artifact.manifest["storageId"], 0)
    backend.upload(target, artifact.manifest["storageId"], 0, data)
    with pytest.raises(DomainError):
        backend.upload(target, artifact.manifest["storageId"], 0, b"changed")
    # Backup repository must survive even if its cluster/resource is administratively deleted.
    with pytest.raises(DomainError):
        service.data.archive(ADMIN, "resources", resource.id, resource.revision)
    with pytest.raises(DomainError):
        service.request(ADMIN, cluster.id, "stop", {}, uuid4().hex)
    backend.remove(target, artifact.manifest["storageId"])
    with pytest.raises(DomainError):
        backend.read(target, artifact.manifest["storageId"], 0)


def test_local_destination_and_s3_self_backup_guard(setup, s3_service):
    manager, service, target, context, _ = setup
    source, _nodes = manager.provisioner.context(context())
    # Original fixture colocates destination and data; this is now an explicit supported option.
    policy = service.set_policy(
        ADMIN,
        source.id,
        {
            "enabled": True,
            "hour": 3,
            "timezone": "UTC",
            "keepLast": 2,
            "targetIds": [target.id],
        },
    )
    assert policy.targetIds == [target.id]
    cluster, _, s3_target = destination(service, manager.secrets, s3_service)
    with pytest.raises(DomainError, match="itself"):
        service.set_policy(
            ADMIN,
            cluster.id,
            {
                "enabled": True,
                "hour": 3,
                "timezone": "UTC",
                "keepLast": 2,
                "targetIds": [s3_target.id],
            },
        )


def test_upgrade_9_preserves_vps_targets_and_accepts_s3(setup):
    from platform_backend.modules.vps.schema import initialize, versions
    from sqlalchemy import delete, inspect

    _manager, service, target, _, _ = setup
    engine = service.store.engine
    with engine.begin() as c:
        # Reconstruct the previous SQLite target table, with one real legacy row.
        c.exec_driver_sql(
            "CREATE TABLE old_backup_targets (id VARCHAR PRIMARY KEY, payload TEXT NOT NULL, vps_id VARCHAR NOT NULL REFERENCES control_hosts(id))"
        )
        c.exec_driver_sql(
            "INSERT INTO old_backup_targets SELECT id,payload,vps_id FROM data_backup_targets"
        )
        c.exec_driver_sql("DROP TABLE data_backup_targets")
        c.exec_driver_sql(
            "ALTER TABLE old_backup_targets RENAME TO data_backup_targets"
        )
        c.execute(delete(versions).where(versions.c.version == 10))
    initialize(engine)
    with service.repository.transaction() as records:
        migrated = records.one("targets", target.id)
        assert migrated.kind == "vps" and migrated.vpsId == target.vpsId
    columns = {
        col["name"]: col for col in inspect(engine).get_columns("data_backup_targets")
    }
    assert columns["vps_id"]["nullable"] and "resource_id" in columns


@pytest.mark.skipif(
    not __import__("os").environ.get("PLATFORM_TEST_POSTGRES_URL"),
    reason="Requires native PostgreSQL",
)
def test_ha_backup_selects_current_primary_without_network_mask(setup, monkeypatch):
    import os
    from types import SimpleNamespace

    import psycopg
    from sqlalchemy.engine import make_url

    manager, _service, _target, context, agents = setup
    cluster, nodes = manager.provisioner.context(context())
    cluster = cluster.model_copy(update={"profile": "ha"})
    candidates = [
        nodes[0].model_copy(
            update={"id": "n" + str(i), "address": address, "instanceId": "i" + str(i)}
        )
        for i, address in enumerate(("127.0.0.2", "127.0.0.1", "127.0.0.3"))
    ]
    url = (
        make_url(os.environ["PLATFORM_TEST_POSTGRES_URL"])
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    manager.provisioner.context = lambda ctx: (cluster, candidates)
    manager.provisioner.admin = SimpleNamespace(
        postgres=lambda *args: psycopg.connect(url, autocommit=True)
    )
    snapshots = []
    original = agents.call

    def call(node, action, payload, *args):
        if action == "snapshot":
            snapshots.append(node.address)
        return original(node, action, payload, *args)

    monkeypatch.setattr(agents, "call", call)
    manager.backup(context())
    assert snapshots == ["127.0.0.1"]
