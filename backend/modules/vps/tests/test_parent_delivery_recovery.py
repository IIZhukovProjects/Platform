from contextlib import nullcontext
from copy import deepcopy
import json
import sys
from types import SimpleNamespace
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.migration_providers import MigrationProviders
from platform_backend.modules.delivery.worker import recovery_migration_id


@pytest.fixture
def scenario():
    baseline = {"configuration": {"hosts": ["source"]}, "configurationRevision": 2, "active": {"releaseId": "release"}}
    current = {**deepcopy(baseline), "revision": 9, "operationId": "child", "needsAttention": True}
    child = {"id": "child", "applicationId": "app", "environmentId": "env", "actorId": "user", "kind": "relocate", "status": "needs_attention", "request": {"planId": "plan"}}
    plan = {"id": "plan", "migrationId": "parent", "applicationId": "app", "environmentId": "env", "releaseId": "release"}
    recovering = {"id": "recover", "status": "queued"}
    events = []
    class Records:
        def one(self, table, identity): return plan
        def environment(self, identity): return deepcopy(current)
    class Service:
        repository = SimpleNamespace(transaction=lambda **k: nullcontext(Records()))
        def recover(self, actor, app, original, key):
            assert events[-1] == "checkpoint"
            events.append(("recover", original, key))
            return recovering
        def operation(self, *a): return recovering
        def relocation_plan(self, *a, **k):
            events.append("replan")
            return SimpleNamespace(id="new-plan", errors=[])
        plan = relocation_plan
    service = Service()
    provider = MigrationProviders(SimpleNamespace(state=SimpleNamespace(delivery=service)), None, lambda op: events.append("checkpoint"))
    operation = {"id": "parent", "targetVpsId": "target", "retryGeneration": 1}
    item = {"id": "item", "kind": "application", "payload": {"applicationId": "app", "environmentId": "env"}}
    step = {"childPlanId": "plan", "operationId": "child", "childBaseline": baseline}
    actor = SimpleNamespace(user_id="user")
    return SimpleNamespace(**locals())


def test_explicit_parent_retry_compensates_then_replans_only_frozen_proof(scenario):
    s = scenario
    assert s.provider.recover_delivery_child(s.actor, s.item, s.operation, s.step, s.child) is False
    assert s.step["recoveryId"] == "recover"
    assert s.step["recoveryIntent"]["operationId"] == "child"
    assert "replan" not in s.events
    s.recovering["status"] = "succeeded"
    s.current.update(operationId=None, needsAttention=False)
    assert s.provider.recover_delivery_child(s.actor, s.item, s.operation, s.step, s.child) is False
    assert s.step["childPlanId"] == "new-plan" and "operationId" not in s.step
    assert s.step["childConfirmKey"].endswith(":retry:1")
    assert s.events.count("replan") == 1
    assert sum(isinstance(e, tuple) for e in s.events) == 1


@pytest.mark.parametrize("drift", ["actor", "plan", "parent", "config"])
def test_unrelated_scope_or_configuration_is_never_redeployed(scenario, drift):
    s = scenario
    if drift == "actor": s.child["actorId"] = "other"
    if drift == "plan": s.child["request"]["planId"] = "other"
    if drift == "parent": s.plan["migrationId"] = "other"
    if drift == "config":
        s.current["configuration"] = {"hosts": ["foreign"]}
        s.child["status"] = "failed"
        s.current.update(operationId=None, needsAttention=False)
    with pytest.raises(DomainError):
        s.provider.recover_delivery_child(s.actor, s.item, s.operation, s.step, s.child)
    assert "replan" not in s.events


def test_no_recovery_without_explicit_retry_and_bounded_compensation(scenario):
    s = scenario
    s.operation["retryGeneration"] = 0
    with pytest.raises(DomainError, match="Explicit"):
        s.provider.recover_delivery_child(s.actor, s.item, s.operation, s.step, s.child)
    assert s.events == []
    s.operation["retryGeneration"] = 4
    s.step["recoveryAttempts"] = 3
    with pytest.raises(DomainError, match="limit"):
        s.provider.recover_delivery_child(s.actor, s.item, s.operation, s.step, s.child)


def test_failed_compensation_next_parent_retry_targets_recovery_operation(scenario):
    s = scenario
    s.provider.recover_delivery_child(s.actor, s.item, s.operation, s.step, s.child)
    s.recovering["status"] = "needs_attention"
    with pytest.raises(DomainError, match="compensation"):
        s.provider.recover_delivery_child(s.actor, s.item, s.operation, s.step, s.child)
    s.operation["retryGeneration"] = 2
    s.recovering["status"] = "queued"
    s.provider.recover_delivery_child(s.actor, s.item, s.operation, s.step, s.child)
    assert s.events[-2][0:2] == ("recover", "recover")


@pytest.mark.parametrize("authorized", [False, True])
def test_worker_inherits_only_exact_original_child_parent_intent(monkeypatch, authorized):
    from sqlalchemy import Table, MetaData, Column, String
    operations = Table("test_operations", MetaData(), Column("id", String))
    parent = {"retryGeneration": 1, "steps": [{"operationId": "child" if authorized else "foreign", "childPlanId": "plan", "recoveryIntent": {"operationId": "child", "generation": 1}}]}
    row = {"actor": "user", "payload": json.dumps(parent)}
    monkeypatch.setitem(sys.modules, "platform_backend.modules.vps.migration_state", SimpleNamespace(operations=operations))
    monkeypatch.setitem(sys.modules, "platform_backend.modules.vps.migration_authority", SimpleNamespace(require_delivery_child=lambda *a: None))
    original = {"id": "child", "actorId": "user", "applicationId": "app", "environmentId": "env", "kind": "relocate", "request": {"planId": "plan"}}
    plan = {"id": "plan", "applicationId": "app", "environmentId": "env", "migrationId": "parent"}
    records = SimpleNamespace(one=lambda table, identity: original if identity == "child" else plan, connection=SimpleNamespace(execute=lambda *a: SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: row))))
    recovery = {"actorId": "user", "applicationId": "app", "environmentId": "env", "request": {"operationId": "child"}}
    if authorized:
        assert recovery_migration_id(records, recovery) == "parent"
    else:
        with pytest.raises(DomainError, match="explicitly retried"):
            recovery_migration_id(records, recovery)


def test_ordinary_recovery_keeps_existing_cross_actor_authorization():
    original = {"id": "child", "actorId": "old-user", "applicationId": "app", "environmentId": "env", "kind": "deploy", "request": {"planId": "plan"}}
    plan = {"id": "plan", "applicationId": "app", "environmentId": "env"}
    records = SimpleNamespace(one=lambda table, identity: original if identity == "child" else plan)
    operation = {"actorId": "authorized-admin", "applicationId": "app", "environmentId": "env", "request": {"operationId": "child"}}
    assert recovery_migration_id(records, operation) is None


def test_retry_from_an_earlier_step_does_not_authorize_new_child_failure(scenario):
    s = scenario
    s.step["childAttemptGeneration"] = 1
    assert s.operation["retryGeneration"] == 1
    with pytest.raises(DomainError, match="Explicit"):
        s.provider.recover_delivery_child(s.actor, s.item, s.operation, s.step, s.child)
    assert s.events == []
