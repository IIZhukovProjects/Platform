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
