"""Domain cutover uses the real delivery repository, frozen suspension fixture."""
from copy import deepcopy
from contextlib import nullcontext
import hashlib
import sys
from types import SimpleNamespace
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.delivery.paused_migration import PausedMigration
from .test_suspension import scenario, pause
from .test_delivery import api


@pytest.fixture
def migrated(scenario, monkeypatch):
    s = scenario
    pause(s)
    assert s.worker.tick()
    with s.service.repository.transaction() as records:
        before = deepcopy(records.environment(s.env))
    item = {"id": "paused", "kind": "paused-application", "payload": {"applicationId": s.app, "environmentId": s.env, "revision": before["revision"], "pausedGatewayProof": {"expectedContainerId": "d" * 64, "expectedImageId": "sha256:" + "e" * 64}}}
    operation = {"id": "migration-test", "sequence": 1, "sourceVpsId": "one", "targetVpsId": "two"}
    authority = SimpleNamespace(require_parent=lambda *a: {"items": [item]}, migration_scope=lambda *a: nullcontext())
    monkeypatch.setitem(sys.modules, "platform_backend.modules.vps.migration_authority", authority)
    calls = []
    content = b"private fixture archive"
    class Agents:
        store = SimpleNamespace(host=lambda identity: {"mesh_ip": "10.77.0.2"})
        fail_retire = False
        def call(self, node, action, payload, ctx, suffix, **kwargs):
            ctx.check()
            calls.append((node.vpsId, action))
            assert action in {"delivery-paused-proof", "delivery-paused-export", "delivery-paused-import", "delivery-paused-retire"}
            if action.endswith("export"):
                return {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content), "rootfsImageId": "sha256:" + "f" * 64, "originalImageId": payload["expectedImageId"]}
            if action.endswith("import"):
                return {"containerId": "1" * 64, "imageId": "sha256:" + "f" * 64, "ip": "10.77.0.2", "stopped": True}
            if action.endswith("retire") and self.fail_retire:
                raise DomainError("unavailable", "simulated cleanup interruption")
            return {"stopped": True}
        def export(self, *a): yield content
        def upload(self, *a, **k): pass
        def publish(self, *a, **k): pass
    agents = Agents()
    checkpoints = []
    provider = PausedMigration(s.service, agents, lambda op: checkpoints.append(deepcopy(op)))
    provider.capacity = lambda *a: None
    return SimpleNamespace(s=s, item=item, operation=operation, agents=agents, provider=provider, calls=calls, before=before, actor=Principal("service:control", True))


def test_adoption_preserves_identity_and_frozen_bindings_without_resume(migrated):
    m = migrated
    assert m.provider.advance(m.actor, m.item, m.operation, {})
    with m.s.service.repository.transaction() as records:
        after = records.environment(m.s.env)
    assert after["active"] is None
    frozen = after["suspended"]
    assert frozen["phase"] == "suspended"
    assert frozen["id"] == m.before["suspended"]["id"]
    assert frozen["versions"] == m.before["suspended"]["versions"]
    assert frozen["data"] == m.before["suspended"]["data"]
    assert frozen["active"]["instances"][0]["image"] == m.before["suspended"]["active"]["instances"][0]["image"]
    assert frozen["active"]["instances"][0]["vpsId"] == "two"
    assert frozen["active"]["gateway"]["vpsId"] == "two"
    assert frozen["proofs"]["di_original"]["expectedImageId"] == "sha256:" + "f" * 64
    assert frozen["migrationReceipt"]["sourceRetained"] is False
    assert after["configuration"] == frozen["configuration"]
    assert after["configurationRevision"] == frozen["configurationRevision"]
    assert all("start" not in action and "restore" not in action for _, action in m.calls)


def test_crash_after_adoption_reconciles_cleanup_without_old_revision(migrated):
    m = migrated
    m.agents.fail_retire = True
    with pytest.raises(DomainError, match="interruption"):
        m.provider.advance(m.actor, m.item, m.operation, {})
    with m.s.service.repository.transaction() as records:
        adopted = records.environment(m.s.env)
    assert adopted["revision"] > m.item["payload"]["revision"]
    assert adopted["suspended"]["migrationReceipt"]["sourceRetained"]
    exports = sum(a.endswith("export") for _, a in m.calls)
    m.agents.fail_retire = False
    assert m.provider.advance(m.actor, m.item, m.operation, {})
    assert sum(a.endswith("export") for _, a in m.calls) == exports


def test_stale_suspension_refused_before_any_native_effect(migrated):
    m = migrated
    with m.s.service.repository.transaction(write=True) as records:
        state = records.environment(m.s.env)
        state["revision"] += 1
        records.save_environment(state)
    with pytest.raises(DomainError, match="changed"):
        m.provider.advance(m.actor, m.item, m.operation, {})
    assert m.calls == []


def test_data_endpoint_rebase_survives_explicit_ordinary_resume(migrated):
    from platform_backend.modules.delivery.repository import releases
    from platform_backend.modules.delivery.planning import Capacity
    from platform_backend.modules.delivery.contracts import Gateway
    from agent.src.tasks.delivery.paused_environment import rebase
    m = migrated
    old = {"id": "connection", "clusterId": "cluster", "host": "10.77.0.1", "port": 5432}
    with m.s.service.repository.transaction(write=True) as records:
        release = records.one(releases, m.before["suspended"]["releaseId"])
        release["manifest"]["components"]["frontend"]["resources"] = {"postgres": {"resource": "database", "access": "read-write", "environment": ["DATABASE_URL"]}}
        records.save(releases, release["id"], release)
        current = records.environment(m.s.env)
        current["suspended"]["versions"]["existing-data:frontend/postgres"] = ["resource", 1, old]
        current["suspended"]["migrationDataReceipts"] = [{"parentId": m.operation["id"], "clusterId": "cluster", "nodeHash": "hash", "connectionEndpoints": [{"connectionId": "connection", "old": {"host": old["host"], "port": old["port"]}, "new": {"host": "10.77.0.2", "port": 15432}}]}]
        records.save_environment(current)
    frozen = ["DATABASE_URL=postgresql://u:p%40ss@10.77.0.1:5432/db?sslmode=disable", "OTEL_RESOURCE_ATTRIBUTES=platform.vps.id=one"]
    actual = []
    original_call = m.agents.call
    def importing(node, action, payload, *a, **k):
        if action.endswith("import") and payload["environmentRebase"]["variables"]:
            actual[:] = rebase(frozen, payload["environmentRebase"])
        return original_call(node, action, payload, *a, **k)
    m.agents.call = importing
    assert m.provider.advance(m.actor, m.item, m.operation, {})
    assert actual == ["DATABASE_URL=postgresql://u:p%40ss@10.77.0.2:15432/db?sslmode=disable", "OTEL_RESOURCE_ATTRIBUTES=platform.vps.id=two"]
    with m.s.service.repository.transaction() as records:
        adopted = records.environment(m.s.env)
    assert adopted["suspended"]["versions"]["secret:test"] == m.before["suspended"]["versions"]["secret:test"]
    m.s.service.dependencies.inspect = lambda *a, **k: ([Capacity("two", "dc", "amd64", 2, 2**30)], {"network": ["hub"], "secret:test": ["sec", 1]})
    m.s.service.dependencies.relocation_guard = lambda *a, **k: {"capacity": [Capacity("two", "dc", "amd64", 2, 2**30)]}
    started = []
    def restore(operation, identity, host, action, payload, check, **kwargs):
        check()
        assert action == "restore" and host == "two"
        assert payload["expectedImageId"] == "sha256:" + "f" * 64
        started.append(identity)
        return {"ip": "10.77.0.2", "port": 19000}
    m.s.agents.call = restore
    m.s.worker.rollout.routes.gateway = lambda *a: Gateway(vpsId="two", ip="10.77.0.2", port=18080)
    response = m.s.client.post(m.s.env_path + "/resumptions", json={"expectedRevision": adopted["revision"], "suspensionId": adopted["suspended"]["id"]}, headers={"Idempotency-Key": "ordinary-resume-after-migration"})
    assert response.status_code == 202, response.text
    assert m.s.worker.tick()
    with m.s.service.repository.transaction() as records:
        restored = records.environment(m.s.env)
    assert restored["suspended"] is None
    assert restored["active"]["instances"][0]["vpsId"] == "two"
    assert started == ["di_original"]
