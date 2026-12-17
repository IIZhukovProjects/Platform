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
    item["payload"]["pausedFootprints"] = {identity: {"archiveBound": 8 * 1024**2} for identity in ("di_original", "delivery_" + hashlib.sha256((s.env + "/private").encode()).hexdigest()[:32])}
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


@pytest.mark.parametrize("remote", [False, True])
def test_data_endpoint_rebase_survives_explicit_ordinary_resume(migrated, remote):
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
    if remote:
        from platform_backend.modules.delivery.management import fingerprint
        m.item["kind"] = "paused-consumer"
        with m.s.service.repository.transaction() as records:
            paused = records.environment(m.s.env)["suspended"]
        m.item["payload"]["pausedRuntimeProof"] = fingerprint([paused["active"], paused["proofs"]])
    frozen = ["DATABASE_URL=postgresql://u:p%40ss@10.77.0.1:5432/db?sslmode=disable", "OTEL_RESOURCE_ATTRIBUTES=platform.vps.id=one"]
    actual = []
    original_call = m.agents.call
    def importing(node, action, payload, *a, **k):
        if action.endswith("import") or action == "delivery-paused-reconfigure":
            if payload["environmentRebase"]["variables"]:
                actual[:] = rebase(frozen, payload["environmentRebase"])
        if action == "delivery-paused-reconfigure":
            return {"containerId": "1" * 64, "imageId": "sha256:" + "f" * 64, "ip": "10.77.0.1", "stopped": True}
        if action == "delivery-paused-reconfigure-finish":
            return {"finished": True}
        return original_call(node, action, payload, *a, **k)
    m.agents.call = importing
    assert m.provider.advance(m.actor, m.item, m.operation, {})
    host = "one" if remote else "two"
    address = "10.77.0.1" if remote else "10.77.0.2"
    assert actual == ["DATABASE_URL=postgresql://u:p%40ss@10.77.0.2:15432/db?sslmode=disable", "OTEL_RESOURCE_ATTRIBUTES=platform.vps.id=" + host]
    with m.s.service.repository.transaction() as records:
        adopted = records.environment(m.s.env)
    assert adopted["suspended"]["versions"]["secret:test"] == m.before["suspended"]["versions"]["secret:test"]
    m.s.service.dependencies.inspect = lambda *a, **k: ([Capacity(host, "dc", "amd64", 2, 2**30)], {"network": ["hub"], "secret:test": ["sec", 1]})
    m.s.service.dependencies.relocation_guard = lambda *a, **k: {"capacity": [Capacity(host, "dc", "amd64", 2, 2**30)]}
    started = []
    def restore(operation, identity, host, action, payload, check, **kwargs):
        check()
        assert action == "restore" and host == ("one" if remote else "two")
        assert payload["expectedImageId"] == "sha256:" + "f" * 64
        started.append(identity)
        return {"ip": address, "port": 19000}
    m.s.agents.call = restore
    m.s.worker.rollout.routes.gateway = lambda *a: Gateway(vpsId=host, ip=address, port=18080)
    response = m.s.client.post(m.s.env_path + "/resumptions", json={"expectedRevision": adopted["revision"], "suspensionId": adopted["suspended"]["id"]}, headers={"Idempotency-Key": "ordinary-resume-after-migration"})
    assert response.status_code == 202, response.text
    assert m.s.worker.tick()
    with m.s.service.repository.transaction() as records:
        restored = records.environment(m.s.env)
    assert restored["suspended"] is None
    assert restored["active"]["instances"][0]["vpsId"] == host
    assert started == ["di_original"]


def test_remote_adoption_recovers_finish_failure_without_reprepare(migrated):
    from platform_backend.modules.delivery.management import fingerprint
    m = migrated
    m.item["kind"] = "paused-consumer"
    m.item["payload"]["pausedRuntimeProof"] = fingerprint([m.before["suspended"]["active"], m.before["suspended"]["proofs"]])
    calls = []
    failing = [True]
    def call(node, action, payload, *a, **k):
        calls.append(action)
        if action == "delivery-paused-reconfigure":
            return {"containerId": "1" * 64, "imageId": "sha256:" + "f" * 64, "ip": "10.77.0.1", "stopped": True}
        assert action == "delivery-paused-reconfigure-finish"
        if failing[0]: raise DomainError("unavailable", "finish interrupted")
        return {"finished": True}
    m.agents.call = call
    with pytest.raises(DomainError, match="interrupted"):
        m.provider.advance(m.actor, m.item, m.operation, {})
    with m.s.service.repository.transaction() as records:
        after = records.environment(m.s.env)
    assert after["suspended"]["proofs"]["di_original"]["expectedContainerId"] == "1" * 64
    assert after["configuration"] == m.before["configuration"]
    assert after["suspended"]["active"]["gateway"] == m.before["suspended"]["active"]["gateway"]
    failing[0] = False
    assert m.provider.advance(m.actor, m.item, m.operation, {})
    assert calls.count("delivery-paused-reconfigure") == 1
    assert calls.count("delivery-paused-reconfigure-finish") == 2


def test_quota_includes_native_peak_and_future_workload_reservations(migrated):
    from urllib.parse import urlsplit, parse_qs
    m = migrated
    class Client:
        def request(self, method, url):
            identity = parse_qs(urlsplit(url).query)["ids"][0]
            return {"instances": [{"id": identity, "pausedTransferSafe": True, "pausedFootprint": {"imageBytes": 100, "rootfsBytes": 120, "writableBytes": 20, "archiveBound": 1024, "peakDiskBytes": 4096}}]}
        def close(self): pass
    m.agents.client = lambda host: Client()
    m.provider.measure_quota(m.actor, m.item, m.before)
    quota = m.item["payload"]["reservation"]
    assert quota["cpu"] > 0 and quota["memory"] > 0
    assert quota["disk"] >= 8192
    assert len(m.item["payload"]["pausedFootprints"]) == 2
    m.item["kind"] = "paused-consumer"
    m.provider.measure_quota(m.actor, m.item, m.before)
    assert len(m.item["payload"]["pausedFootprints"]) == 1
    assert m.item["payload"]["reservation"]["disk"] >= 4096


@pytest.mark.parametrize("remote", [False, True])
def test_native_generation_advances_real_high_agent_fence(migrated, tmp_path, remote):
    from agent.src.settings import Settings
    from agent.src.tasks.runtime import DataRuntime
    from platform_backend.modules.delivery.management import fingerprint
    m = migrated
    with m.s.service.repository.transaction(write=True) as records:
        state = records.environment(m.s.env)
        state["sequence"] = 37
        records.save_environment(state)
    if remote:
        m.item["kind"] = "paused-consumer"
        m.item["payload"]["pausedRuntimeProof"] = fingerprint([state["suspended"]["active"], state["suspended"]["proofs"]])
    native = DataRuntime(Settings.load(tmp_path, "test-agent-token-that-is-long-enough"))
    identity = "di_original"
    with native.instance(identity, 37 * 1000000 + 1): pass
    original = m.agents.call
    generations = []
    def call(node, action, payload, ctx, *a, **k):
        generations.append(ctx.job["generation"])
        assert ctx.job["generation"] == 38
        with native.instance(node.instanceId, ctx.job["generation"] * 1000000 + ctx.job["fence"]):
            if action == "delivery-paused-reconfigure":
                return {"containerId": "1" * 64, "imageId": "sha256:" + "f" * 64, "ip": "10.77.0.1", "stopped": True}
            if action == "delivery-paused-reconfigure-finish": return {"finished": True}
            return original(node, action, payload, ctx, *a, **k)
    m.agents.call = call
    try:
        step = {}
        assert m.provider.advance(m.actor, m.item, m.operation, step)
        assert step["nativeGeneration"] == 38 and generations
        with m.s.service.repository.transaction() as records:
            assert records.environment(m.s.env)["sequence"] == 38
        with pytest.raises(ValueError, match="Stale"):
            with native.instance(identity, 37 * 1000000 + 1): pass
    finally:
        native.close()


def test_generation_cas_before_checkpoint_crash_has_no_effect_and_re_reserves(migrated):
    m = migrated
    with m.s.service.repository.transaction(write=True) as records:
        state = records.environment(m.s.env)
        state["sequence"] = 37
        records.save_environment(state)
    def crash(op): raise RuntimeError("crash after generation CAS")
    m.provider.checkpoint = crash
    with pytest.raises(RuntimeError, match="generation CAS"):
        m.provider.advance(m.actor, m.item, m.operation, {})
    assert m.calls == []
    with m.s.service.repository.transaction() as records:
        assert records.environment(m.s.env)["sequence"] == 38
    m.provider.checkpoint = lambda op: None
    step = {}
    assert m.provider.advance(m.actor, m.item, m.operation, step)
    assert step["nativeGeneration"] == 39
    with m.s.service.repository.transaction() as records:
        current = records.environment(m.s.env)
    # A successor sequence invalidates a persisted generation before native I/O.
    current["sequence"] = 40
    with pytest.raises(DomainError, match="superseded"):
        m.provider.reserve_native_generation(m.item, m.operation, step, current)


def test_retry_after_reserved_checkpoint_reuses_same_native_generation(migrated):
    m = migrated
    with m.s.service.repository.transaction(write=True) as records:
        state = records.environment(m.s.env)
        state["sequence"] = 37
        records.save_environment(state)
    original = m.agents.call
    failed, generations = [False], []
    def call(node, action, payload, ctx, *a, **k):
        generations.append(ctx.job["generation"])
        if action.endswith("export") and not failed[0]:
            failed[0] = True
            raise DomainError("unavailable", "temporary interruption")
        return original(node, action, payload, ctx, *a, **k)
    m.agents.call = call
    step = {}
    with pytest.raises(DomainError, match="interruption"):
        m.provider.advance(m.actor, m.item, m.operation, step)
    assert step["nativeGeneration"] == 38
    assert m.provider.advance(m.actor, m.item, m.operation, step)
    assert set(generations) == {38}
    with m.s.service.repository.transaction() as records:
        assert records.environment(m.s.env)["sequence"] == 38
