"""Exercise the real HTTP contract and durable parent recovery, without VPS I/O."""

import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from platform_backend.app import create_app
from platform_backend.modules.vps import migration_state
from platform_backend.modules.vps.migration_worker import MigrationWorker
from platform_backend.modules.vps.repository import hosts
from .test_migrations import ADMIN, migrations, store


def test_http_plan_confirmation_history_and_idempotency(migrations, store):
    app = create_app(store, "migration-api-test-controller")
    app.state.vps_migrations.native_reader = migrations.native_reader
    with TestClient(app, headers={"Authorization": "Bearer migration-api-test-controller"}) as api:
        path = "/api/v1/vps/vps_one"
        denied = api.post(path + "/migration-plans", json={"targetVpsId": "vps_two", "pipeline": "workloads"}, headers={"Authorization": "invalid"})
        assert denied.status_code == 401
        invalid = api.post(path + "/migration-plans", json={"targetVpsId": "vps_two", "pipeline": "anything"})
        assert invalid.status_code == 422
        response = api.post(path + "/migration-plans", json={"targetVpsId": "vps_two", "pipeline": "workloads"})
        assert response.status_code == 201, response.text
        plan = response.json()
        assert plan["canExecute"] and "nativeHash" not in plan
        missing_key = api.post(path + "/migrations", json={"planId": plan["id"]})
        assert missing_key.status_code == 422
        response = api.post(path + "/migrations", json={"planId": plan["id"]}, headers={"Idempotency-Key": "approve-once"})
        assert response.status_code == 202, response.text
        operation = response.json()
        assert api.post(path + "/migrations", json={"planId": plan["id"]}, headers={"Idempotency-Key": "approve-once"}).json() == operation
        assert api.get(path + "/migrations").json() == [operation]
        assert api.get("/api/v1/vps/vps_two/migrations/" + operation["id"]).status_code == 404
        assert "sourceProof" not in response.text and "checkpoint" not in response.text


def test_capacity_drop_after_preview_prevents_any_drain(migrations, store):
    plan = migrations.prepare(ADMIN, "vps_one", "vps_two", "workloads")
    saved = migrations.records.get_plan(plan["id"])
    saved["reservation"]["memory"] = 2 * 1024**3
    with store.engine.begin() as connection:
        connection.execute(update(migration_state.plans).where(migration_state.plans.c.id == plan["id"]).values(payload=json.dumps(saved)))
        observation = json.loads(store.host("vps_two")["observation"])
        observation["memory"]["availableBytes"] = 1024**2
        connection.execute(update(hosts).where(hosts.c.id == "vps_two").values(observation=json.dumps(observation)))
    import pytest
    from platform_backend.common.errors import DomainError
    with pytest.raises(DomainError, match="capacity changed"):
        migrations.start(ADMIN, "vps_one", plan["id"], "stale-capacity")
    with store.engine.connect() as connection:
        assert not connection.execute(select(migration_state.locks)).first()
    assert "migrationId" not in json.loads(store.host("vps_one")["public"])


def test_crashed_coordinator_is_reclaimed_and_public_projection_hides_capsule(migrations, store):
    from platform_backend.modules.vps.migrations import public_operation
    plan = migrations.prepare(ADMIN, "vps_one", "vps_two", "workloads")
    parent = migrations.start(ADMIN, "vps_one", plan["id"], "reclaim")
    records = migrations.records
    assert records.claim("old-process")["id"] == parent["id"]
    saved = records.get(parent["id"])
    saved["steps"] = [{"id": "fixture", "label": "Fixture", "status": "running", "platformCapsule": "private-test-material"}]
    records.persist(parent["id"], "old-process", saved)
    with store.engine.begin() as connection:
        connection.execute(update(migration_state.operations).where(migration_state.operations.c.id == parent["id"]).values(lease=0))
    assert records.claim("replacement-process")["id"] == parent["id"]
    assert records.get(parent["id"])["steps"][0]["platformCapsule"] == "private-test-material"
    assert "private-test-material" not in json.dumps(public_operation(records.get(parent["id"])))
    assert records.claim("another-process") is None


def test_worker_completes_only_after_full_native_empty_proof(migrations, store, monkeypatch):
    from platform_backend.modules.vps import detachment
    app = SimpleNamespace(state=SimpleNamespace(vps_migrations=migrations))
    plan = migrations.prepare(ADMIN, "vps_one", "vps_two", "workloads")
    parent = migrations.start(ADMIN, "vps_one", plan["id"], "worker-complete")
    monkeypatch.setattr(detachment, "read_inventory", lambda *a: {"instances": [], "legacyProjectCount": 0})
    worker = MigrationWorker(app, store)
    assert worker.tick()
    saved = migrations.records.get(parent["id"])
    assert saved["status"] == "succeeded" and saved["canDetach"]
    with store.engine.connect() as connection:
        assert not connection.execute(select(migration_state.locks)).first()
    assert json.loads(store.host("vps_one")["public"])["schedulingEnabled"] is False


def test_unknown_native_arrival_blocks_completion_and_retains_reservations(migrations, store):
    app = SimpleNamespace(state=SimpleNamespace(vps_migrations=migrations))
    plan = migrations.prepare(ADMIN, "vps_one", "vps_two", "workloads")
    parent = migrations.start(ADMIN, "vps_one", plan["id"], "worker-native-arrival")
    value = migrations.native_reader()
    value.update(sourceVpsId="vps_one", docker={"containers": [{"containerId": "foreign", "name": "unowned"}]})
    migrations.native_reader = lambda *a: value
    worker = MigrationWorker(app, store)
    assert worker.tick()
    saved = migrations.records.get(parent["id"])
    assert saved["status"] == "failed" and not saved["canDetach"]
    assert "unknown-native" in saved["error"]
    with store.engine.connect() as connection:
        assert set(connection.scalars(select(migration_state.locks.c.host))) == {"vps_one", "vps_two"}


def test_control_mutation_arriving_after_plan_blocks_admission(migrations, store):
    import pytest
    from platform_backend.common.errors import DomainError
    plan = migrations.prepare(ADMIN, "vps_one", "vps_two", "workloads")
    store.enqueue("vps_two", "vps.command", {"argv": ["true"]}, "interleaved")
    with pytest.raises(DomainError, match="control mutations"):
        migrations.start(ADMIN, "vps_one", plan["id"], "blocked-admission")
    with store.engine.connect() as connection:
        assert not connection.execute(select(migration_state.locks)).first()


def test_reserved_host_refuses_generic_control_enqueue_and_dispatch(migrations, store):
    import pytest
    from platform_backend.common.errors import DomainError
    from platform_backend.modules.vps.service import authorize_queued_command
    plan = migrations.prepare(ADMIN, "vps_one", "vps_two", "workloads")
    migrations.start(ADMIN, "vps_one", plan["id"], "control-guard")
    with pytest.raises(DomainError, match="reserved"):
        store.enqueue("vps_two", "vps.command", {"argv": ["true"]}, "unauthorized-command")
    with pytest.raises(DomainError, match="reserved"):
        authorize_queued_command(store, {"host_id": "vps_one", "kind": "vps.service-action", "input": "{}"})
    assert store.enqueue("vps_one", "vps.observe", {}, "observation")["status"] == "queued"


def test_coalesced_platform_zone_reference_rejects_remote_running_work(migrations, store, monkeypatch):
    from platform_backend.modules.vps import migrations as module
    from platform_backend.common.errors import DomainError
    import pytest
    reference = {"kind": "platform-monitor-reference", "payload": {"configuration": {"zoneId": "obs_owned"}}}
    snapshot = {"workloads": [], "excluded": [], "infrastructure": [{"id": "platform-monitor-reference:obs_owned", "kind": "platform-monitor-reference", "label": "Platform API reference", "method": "dedicated-infrastructure", "blockers": [], "payload": reference["payload"]}]}
    native = migrations.native_reader()
    native["platform"]["installations"] = [{"installationId": "ctl_fixture", "components": [{"role": "api", "containerId": "native-api"}]}]
    migrations.native_reader = lambda *a: native
    from copy import deepcopy
    monkeypatch.setattr(module, "inventory", lambda *a: deepcopy(snapshot))
    plan = migrations.prepare(ADMIN, "vps_one", "vps_two", "infrastructure")
    # The evaluator runs outside source/target, so host-only admission misses it.
    store.enqueue("remote-evaluator", "observability.monitoring", {"zoneId": "obs_owned"}, "busy-evaluator")
    with pytest.raises(DomainError, match="observability jobs"):
        migrations.start(ADMIN, "vps_one", plan["id"], "infra-zone-lock")
    with store.engine.connect() as connection:
        assert not connection.execute(select(migration_state.operations)).first()
        assert not connection.execute(select(migration_state.locks)).first()
