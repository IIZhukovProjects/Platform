"""Real SQL catalog fixtures prove atomic identity-preserving cutover/recovery."""

from contextlib import contextmanager
from types import SimpleNamespace
import pytest
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.data.repository import infrastructure_repository, now
from platform_backend.modules.data.models import Cluster, Connection, NodeAssignment
from platform_backend.infrastructure.data.cold_transfer import relocate_single
from platform_backend.common.errors import DomainError


@pytest.mark.parametrize("kind,engine", [("postgresql", "postgresql"), ("kv", "valkey"), ("s3", "garage")])
@pytest.mark.parametrize("phase", ["ready", "stopped"])
@pytest.mark.parametrize("paused", [False, True])
def test_cutover_preserves_sql_identity_and_recovers_committed_result(store, monkeypatch, kind, engine, phase, paused):
    repo = infrastructure_repository(store.engine)
    timestamp = now()
    cluster = Cluster(id="cluster", revision=1, createdAt=timestamp, updatedAt=timestamp,
                      name="fixture", kind=kind, engine=engine, management="managed",
                      phase=phase, generation=2, adminConnectionId="connection")
    source = NodeAssignment(id="node", revision=1, createdAt=timestamp, updatedAt=timestamp,
                            clusterId=cluster.id, vpsId="vps_one", address="10.77.0.1",
                            instanceId="stable", zone="one", port=28000,
                            cpu=1, memoryBytes=1024**3, diskBytes=1024**3, state="running")
    from sqlalchemy import insert, select
    from platform_backend.modules.vps.repository import hosts
    with store.engine.begin() as sql:
        host = dict(sql.execute(select(hosts).where(hosts.c.id == "vps_one")).mappings().one())
        host.update(id="vps_two", name="two", mesh_ip="10.77.0.2")
        sql.execute(insert(hosts).values(**host))
    destination = source.model_copy(update={"vpsId": "vps_two", "address": "10.77.0.2", "port": 28032})
    connection = Connection(id="connection", revision=1, createdAt=timestamp, updatedAt=timestamp,
                            clusterId=cluster.id, name="admin", purpose="administration",
                            host=source.address, port=source.port + (3 if kind == "s3" else 0),
                            database="admin", credentialRef="same-secret", tlsMode="disable")
    with repo.transaction() as records:
        records.catalog.save("clusters", cluster, new=True)
        records.catalog.save("connections", connection, new=True)
        records.save("nodes", source, new=True)
    class Context:
        request = {"migrationInput": {"migrationId": "parent", "nodeHash": "hash"}}
        job = {"id": "fixture", "generation": 2}
        @contextmanager
        def transaction(self):
            with repo.transaction() as records:
                yield records
        def save(self):
            pass
        def check(self):
            pass
    ctx = Context()
    if paused:
        import json
        from sqlalchemy import insert
        from platform_backend.modules.delivery.repository import environments
        from platform_backend.infrastructure.delivery.suspension_data import SuspensionData
        checker = SuspensionData.__new__(SuspensionData)
        with repo.transaction() as records:
            entry = checker._entry(records, cluster, SimpleNamespace(id="app", projectId="project"),
                                   SimpleNamespace(id="paused-env"), require_backup=False)
            environment = {"id": "paused-env", "revision": 17, "operationId": None,
                "configuration": {"resources": {"db": cluster.id}}, "active": None,
                "suspended": {"frozen": "keep", "data": {"applicationId": "app", "projectId": "project",
                    "environmentId": "paused-env", "clusters": [{**entry, "revision": cluster.revision}]}}}
            records.connection.execute(insert(environments).values(id="paused-env", payload=json.dumps(environment)))
    calls = []
    def transfer(*args, **kwargs):
        proof = {"archive": {"images": ["image"]}, "imported": True, "sourceContainers": [{"id": "a" * 64, "image": "sha256:" + "b" * 64}], "serviceImages": {"db": "image"}}
        ctx.request["coldTransfer"] = proof
        return proof
    monkeypatch.setattr("platform_backend.infrastructure.data.cold_transfer.transfer_volume", transfer)
    def agent_call(node, action, payload, *a, **k):
        calls.append(action)
        if action == "apply":
            import json
            service = json.loads(payload["files"]["compose.json"])["services"]["db"]
            assert service["image"] == "image"
            assert service["pull_policy"] == "never"
        return {"images": ["image"]}
    provisioner = SimpleNamespace(
        agents=SimpleNamespace(call=agent_call),
        secret=lambda _: "{}", bundles=SimpleNamespace(render=lambda *a: {"files": {"compose.json": '{"services":{"db":{"image":"mutable:latest"}}}'}}),
        health=SimpleNamespace(inspect=lambda *a: {"healthy": True}))
    authority = []
    def authorize(records, current):
        authority.append(current.id)
    assert relocate_single(provisioner, ctx, source, destination, authorize)["catalogSwitched"]
    with repo.transaction() as records:
        assert records.one("nodes", source.id).address == destination.address
        final = records.catalog.one("connections", connection.id)
        assert final.credentialRef == connection.credentialRef
        assert final.port == destination.port + (3 if kind == "s3" else 0)
        assert records.catalog.one("clusters", cluster.id).phase == phase
        if paused:
            from sqlalchemy import select
            from platform_backend.modules.delivery.repository import environments
            snapshot = json.loads(records.connection.scalar(select(environments.c.payload).where(environments.c.id == "paused-env")))
            assert snapshot["revision"] == 17
            assert snapshot["suspended"]["frozen"] == "keep"
            recipe = snapshot["suspended"]["data"]["clusters"][0]
            current_cluster = records.catalog.one("clusters", cluster.id)
            expected = checker._entry(records, current_cluster, SimpleNamespace(id="app", projectId="project"),
                                      SimpleNamespace(id="paused-env"), require_backup=False)
            assert recipe["ownership"] == expected["ownership"]
            assert recipe["revision"] == current_cluster.revision
    previous_calls = calls.copy()
    assert relocate_single(provisioner, ctx, source, destination, authorize)["reconciled"]
    assert calls == previous_calls + (["cold-volume-status"] if phase == "stopped" else []) + ["cold-volume-retire"]
    assert ("stop" in calls) is (phase == "stopped")
    assert len(authority) == 3
