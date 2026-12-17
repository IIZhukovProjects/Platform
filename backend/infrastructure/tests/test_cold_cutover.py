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
def test_cutover_preserves_sql_identity_and_recovers_committed_result(store, monkeypatch, kind, engine, phase):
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
        request = {}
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
    calls = []
    def transfer(*args, **kwargs):
        proof = {"archive": {"images": ["image"]}, "imported": True, "serviceImages": {"db": "image"}}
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
    previous_calls = calls.copy()
    assert relocate_single(provisioner, ctx, source, destination, authorize)["reconciled"]
    assert calls == previous_calls
    assert ("stop" in calls) is (phase == "stopped")
    assert len(authority) == 3
