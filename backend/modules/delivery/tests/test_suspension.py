"""Pause/restore preserves the exact release and survives partial work and crashes."""

import time
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import TerminalAgentTaskFailed
from platform_backend.infrastructure.execution import LeaseLost
from platform_backend.modules.delivery.contracts import (
    ActiveEnvironment,
    Gateway,
    RelocationProof,
)
from platform_backend.modules.delivery.planning import Capacity
from platform_backend.modules.delivery.repository import (
    catalog_in_use,
    jobs,
    releases,
    vps_consumers,
)
from platform_backend.modules.delivery.suspension import plan
from platform_backend.modules.delivery.worker import DeliveryWorker, OperationContext
from platform_backend.modules.identity.permissions import Principal

from .test_delivery import api as api
from .test_delivery import manifest
from .test_undeploy import active_environment


@pytest.fixture
def scenario(api):
    client, service, _, runner, path, env_path = api
    app, env, active = active_environment(api)
    active["configurationRevision"] = 0
    active = ActiveEnvironment.model_validate(active).model_dump()
    spec = manifest().model_dump(by_alias=True)
    spec["components"]["frontend"]["image"] = active["instances"][0]["image"]
    with service.repository.transaction(write=True) as records:
        records.add(
            releases,
            active["releaseId"],
            dict(
                id=active["releaseId"],
                applicationId=app,
                commitSha="a" * 40,
                manifest=spec,
            ),
            application=app,
        )
        state = records.environment(env)
        state.update(
            active=active,
            configuration={"hosts": ["one"], "resources": {}, "secrets": {}},
        )
        records.save_environment(state)
    events = []

    class Data:
        def inspect(self, *args, **kwargs):
            return dict(
                clusters=[],
                resourceIds=[],
                applicationId=app,
                environmentId=env,
                projectId="project",
            )

        def backup(self, actor, saved, context):
            events.append("backup")
            return dict(dataJobs={}, dataBackups={})

        def stop(self, actor, saved, context):
            events.append("stop-data")

        def start(self, actor, saved, context):
            events.append("start-data")

    class Agents:
        running = True
        fail = None
        suffixes = []

        def relocation_proofs(self, endpoints):
            return {
                p.id: SimpleNamespace(
                    running=self.running,
                    containerId="b" * 64,
                    relocation=RelocationProof(
                        safe=True,
                        reasons=[],
                        imageId="sha256:" + "c" * 64,
                        imageReference=p.image.reference,
                    ),
                )
                for p in endpoints
            }

        def observe(self, host, ids):
            return {
                ident: SimpleNamespace(running=self.running, containerId="b" * 64)
                for ident in ids
            }

        def call(self, operation, ident, host, action, payload, check, **kwargs):
            check()
            self.suffixes.append(kwargs.get("suffix"))
            if self.fail:
                failure, self.fail = self.fail, None
                raise failure("unavailable", "terminal task failed")
            if ident == "gateway":
                return {}
            assert (
                payload["expectedContainerId"] == "b" * 64
                and payload["expectedImageId"] == "sha256:" + "c" * 64
            )
            if action == "stop":
                assert payload["retain"] is True
                self.running = False
                return {}
            assert action == "restore"
            with service.repository.transaction() as records:
                assert (
                    records.environment(operation["environmentId"])[
                        "pendingReservations"
                    ]["one"]["memory"]
                    > 0
                )
            self.running = True
            return dict(ip="10.77.0.1", port=19000, containerId="b" * 64)

        def ready(self, url, check, **kwargs):
            check()

    class Routes:
        gateway_id = staticmethod(lambda env: "gateway")

        def removal_pools(self, *args):
            return []

        def remove_public(self, *args, **kwargs):
            events.append("remove-public")

        def dns(self, *args):
            events.append("dns")

        def gateway(self, *args):
            return Gateway.model_validate(active["gateway"])

    service.dependencies.suspension = Data()
    service.dependencies.inspect = lambda *a, **k: (
        [Capacity("one", "dc", "amd64", 2, 2**30)],
        {"network": ["hub"], "secret:test": ["sec", 1]},
    )
    service.dependencies.relocation_guard = lambda *a, **k: dict(
        capacity=[Capacity("one", "dc", "amd64", 2, 2**30)]
    )
    agents = Agents()
    worker = DeliveryWorker(
        service,
        None,
        None,
        SimpleNamespace(delivery=service, agents=agents, routes=Routes()),
    )
    return SimpleNamespace(
        client=client,
        service=service,
        app=app,
        env=env,
        active=active,
        worker=worker,
        agents=agents,
        path=path,
        env_path=env_path,
        events=events,
        runner=runner,
    )


def preview(s):
    response = s.client.post(
        s.env_path + "/suspension-plans", json={"expectedRevision": 1}
    )
    assert response.status_code == 201, response.text
    return response.json()


def pause(s):
    candidate = preview(s)
    response = s.client.post(
        s.env_path + "/suspensions",
        json={"planId": candidate["id"]},
        headers={"Idempotency-Key": "pause"},
    )
    assert response.status_code == 202, response.text
    return response.json()


def state(s):
    return s.client.get(s.path + "/delivery").json()["environments"][0]


def test_pause_restore_exact_release_without_build_migration_or_provision(scenario):
    s = scenario
    candidate = preview(s)
    assert s.events == [] and state(s)["active"] == s.active
    response = s.client.post(
        s.env_path + "/suspensions",
        json={"planId": candidate["id"]},
        headers={"Idempotency-Key": "pause"},
    )
    operation = response.json()
    assert (
        s.client.post(
            s.env_path + "/suspensions",
            json={"planId": candidate["id"]},
            headers={"Idempotency-Key": "pause"},
        ).json()["id"]
        == operation["id"]
    )
    assert s.worker.tick()
    current = state(s)
    assert current["active"] is None and current["suspended"]["phase"] == "suspended"
    assert not s.agents.running
    assert current["suspended"]["active"] == s.active
    assert vps_consumers(s.service.repository.engine, "one")
    with s.service.repository.transaction() as records:
        assert catalog_in_use(records.connection, "services", "svc_test")
        assert catalog_in_use(records.connection, "environments", s.env)
    for suffix, body in [
        ("/deployment-plans", {"releaseId": "release_original"}),
        ("/reconciliation", {}),
        (
            "/delivery-configuration",
            {"expectedRevision": 0, "configuration": {"hosts": ["one"]}},
        ),
        ("/undeployments", {"expectedRevision": 2, "deploymentId": "deploy_original"}),
    ]:
        method = "put" if suffix == "/delivery-configuration" else "post"
        assert (
            getattr(s.client, method)(
                s.env_path + suffix, json=body, headers={"Idempotency-Key": "blocked"}
            ).status_code
            == 409
        )
    restored = s.client.post(
        s.env_path + "/resumptions",
        json={"expectedRevision": current["revision"], "suspensionId": operation["id"]},
        headers={"Idempotency-Key": "resume"},
    )
    assert restored.status_code == 202, restored.text
    assert s.worker.tick()
    current = state(s)
    assert current["active"] == s.active and current["suspended"] is None
    assert s.agents.running and s.events.count("backup") == 1
    assert (
        "start-data" in s.events
        and s.runner.commits == []
        and s.service.source.calls == 0
    )
    assert not current["pendingReservations"]



def test_resume_adopts_republished_gateway_port(scenario):
    s = scenario
    operation = pause(s)
    assert s.worker.tick()
    current = state(s)
    gateway = Gateway.model_validate(s.active["gateway"])
    new_gateway = gateway.model_copy(update={"port": gateway.port + 1})
    s.worker.rollout.routes.gateway = lambda *args: new_gateway
    with s.service.repository.transaction(write=True) as records:
        release = records.one(releases, s.active["releaseId"])
        release["manifest"]["components"]["frontend"]["clients"] = {
            "BACKEND_URL": "frontend"
        }
        records.save(releases, release["id"], release)
    resumed = s.client.post(
        s.env_path + "/resumptions",
        json={"expectedRevision": current["revision"], "suspensionId": operation["id"]},
        headers={"Idempotency-Key": "republished-gateway"},
    )
    assert resumed.status_code == 202
    assert s.worker.tick()
    current = state(s)
    assert current["active"] == {**s.active, "gateway": new_gateway.model_dump()}
    assert current["suspended"] is None
    assert current["clientsNeedRefresh"] is True

def test_stale_plan_and_non_admin_are_rejected_before_effects(scenario):
    s = scenario
    candidate = preview(s)
    with s.service.repository.transaction(write=True) as records:
        current = records.environment(s.env)
        current["revision"] += 1
        records.save_environment(current)
    assert (
        s.client.post(
            s.env_path + "/suspensions",
            json={"planId": candidate["id"]},
            headers={"Idempotency-Key": "stale"},
        ).status_code
        == 412
    )
    with pytest.raises(DomainError, match="administrator"):
        plan(s.service, Principal("member", False), s.app, s.env, 2)
    assert not s.events


def test_failed_terminal_agent_task_can_retry_same_parent_with_new_action_attempt(
    scenario,
):
    s = scenario
    operation = pause(s)
    s.agents.fail = TerminalAgentTaskFailed
    assert s.worker.tick()
    assert state(s)["needsAttention"]
    failed = s.client.get(s.path + "/delivery/operations/" + operation["id"]).json()
    assert failed["status"] == "needs_attention" and failed["request"]["agentAttempts"]
    retried = s.client.post(s.path + "/suspensions/" + operation["id"] + "/retry")
    assert retried.status_code == 202 and retried.json()["id"] == operation["id"]
    assert s.worker.tick()
    assert state(s)["suspended"]["phase"] == "suspended"
    assert any(v.endswith("attempt-1") for v in s.agents.suffixes)


@pytest.mark.parametrize("kind", ["suspend", "resume"])
def test_crash_after_cutover_is_completed_from_atomic_marker(
    scenario, monkeypatch, kind
):
    s = scenario
    operation = pause(s)
    if kind == "resume":
        assert s.worker.tick()
        current = state(s)
        operation = s.client.post(
            s.env_path + "/resumptions",
            json={
                "expectedRevision": current["revision"],
                "suspensionId": operation["id"],
            },
            headers={"Idempotency-Key": "resume-crash"},
        ).json()

    def crash(*args, **kwargs):
        raise LeaseLost("fixture worker died after cutover")

    monkeypatch.setattr(OperationContext, "finish", crash)
    assert s.worker.tick()
    with s.service.repository.transaction(write=True) as records:
        records.connection.execute(
            update(jobs)
            .where(jobs.c.id == operation["id"])
            .values(lease=time.time() - 1)
        )
    s.service.repository.claim("replacement", {"nothing"})
    result = s.client.get(s.path + "/delivery/operations/" + operation["id"]).json()
    assert (
        result["status"] == "succeeded"
        and result["result"]["releaseId"] == "release_original"
    )
    assert state(s)["operationId"] is None and not state(s)["needsAttention"]


@pytest.mark.parametrize("which", ["gateway", "dns"])
def test_failed_route_receipt_can_retry_same_resume(scenario, which):
    s = scenario
    operation = pause(s)
    assert s.worker.tick()
    current = state(s)
    resumed = s.client.post(
        s.env_path + "/resumptions",
        json={"expectedRevision": current["revision"], "suspensionId": operation["id"]},
        headers={"Idempotency-Key": "route-resume"},
    ).json()
    routes = s.worker.rollout.routes
    original = getattr(routes, which)
    seen = []

    def failure(*args, **kwargs):
        suffix = args[-1]
        seen.append(suffix)
        if len(seen) == 1:
            raise TerminalAgentTaskFailed(
                "unavailable", "fixture terminal route task failure"
            )
        return original(*args, **kwargs)

    setattr(routes, which, failure)
    assert s.worker.tick() and state(s)["needsAttention"]
    assert (
        s.client.post(s.path + "/suspensions/" + resumed["id"] + "/retry").status_code
        == 202
    )
    assert s.worker.tick()
    assert state(s)["suspended"] is None
    assert seen[0].endswith("attempt-0") and seen[-1].endswith("attempt-1")


def test_unknown_agent_outcome_keeps_task_identity_for_retry(scenario):
    s = scenario
    operation = pause(s)
    s.agents.fail = DomainError
    assert s.worker.tick() and state(s)["needsAttention"]
    failed = s.client.get(s.path + "/delivery/operations/" + operation["id"]).json()
    assert failed["request"]["agentAttempts"] == {}
    assert (
        s.client.post(s.path + "/suspensions/" + operation["id"] + "/retry").status_code
        == 202
    )
    assert s.worker.tick()
    assert s.agents.suffixes[0] == s.agents.suffixes[1]


@pytest.mark.parametrize("partial", [False, True])
def test_v45_upgrade_adds_suspension_plans_without_touching_existing_data(
    tmp_path, partial
):
    from sqlalchemy import create_engine, delete, insert, inspect, select

    from platform_backend.modules.delivery.suspension import suspension_plans
    from platform_backend.modules.vps.schema import initialize, versions

    engine = create_engine("sqlite:///" + str(tmp_path / "old.db"))
    try:
        initialize(engine)
        with engine.begin() as connection:
            connection.execute(delete(versions).where(versions.c.version == 46))
            suspension_plans.drop(connection)
            if partial:
                suspension_plans.create(connection)
                for index in suspension_plans.indexes:
                    index.drop(connection)
        initialize(engine)
        with engine.begin() as connection:
            connection.execute(
                insert(suspension_plans).values(
                    id="retained", application="app", payload="{}"
                )
            )
        initialize(engine)
        with engine.connect() as connection:
            assert connection.scalar(select(suspension_plans.c.id)) == "retained"
            assert connection.execute(
                select(versions.c.version).where(versions.c.version == 46)
            ).scalars().all() == [46]
        assert "ix_delivery_suspension_plans_application" in {
            row["name"] for row in inspect(engine).get_indexes(suspension_plans.name)
        }
    finally:
        engine.dispose()


@pytest.mark.parametrize("fails", [False, True])
def test_public_ingress_is_probed_and_failed_activation_is_withdrawn(scenario, fails):
    s = scenario
    with s.service.repository.transaction(write=True) as records:
        current = records.environment(s.env)
        current["configuration"]["ingressPoolId"] = "edge"
        records.save_environment(current)
    routes = s.worker.rollout.routes
    edge = SimpleNamespace(id="edge")
    routes.traffic = SimpleNamespace(repository=SimpleNamespace(one=lambda ident: edge))
    routes.candidate = lambda *args: "owned-spec"
    public = {"enabled": False, "probed": False}

    def apply(*args):
        public["enabled"] = True
        return edge

    def probe(*args):
        public["probed"] = True
        if fails:
            raise DomainError("unavailable", "fixture public ingress failed")

    def remove(*args, **kwargs):
        public["enabled"] = False

    routes.apply_public, routes.probe_public, routes.remove_public = (
        apply,
        probe,
        remove,
    )
    operation = pause(s)
    assert s.worker.tick()
    current = state(s)
    s.client.post(
        s.env_path + "/resumptions",
        json={"expectedRevision": current["revision"], "suspensionId": operation["id"]},
        headers={"Idempotency-Key": "public-resume"},
    )
    assert s.worker.tick()
    assert public["probed"]
    assert public["enabled"] is not fails
    assert state(s)["needsAttention"] is fails


def test_failed_read_only_preflight_leaves_running_app_available_for_new_plan(scenario):
    s = scenario
    operation = pause(s)
    s.agents.running = False
    assert s.worker.tick()
    current = state(s)
    assert current["active"] == s.active and current.get("suspended") is None
    assert not current["needsAttention"] and current["operationId"] is None
    assert not s.events
    result = s.client.get(s.path + "/delivery/operations/" + operation["id"]).json()
    assert result["status"] == "failed"


def test_legacy_deployment_without_resource_receipts_still_pins_resolved_resources_and_connections(
    scenario,
):
    s = scenario
    inspect = s.service.dependencies.inspect

    def resolved(*args, **kwargs):
        hosts, versions = inspect(*args, **kwargs)
        versions["existing-data:frontend/postgres"] = [
            "dr_actual",
            1,
            {"id": "conn_actual"},
        ]
        return hosts, versions

    s.service.dependencies.inspect = resolved
    candidate = preview(s)
    assert candidate["data"]["resourceIds"] == ["dr_actual"]
    response = s.client.post(
        s.env_path + "/suspensions",
        json={"planId": candidate["id"]},
        headers={"Idempotency-Key": "pin-legacy"},
    )
    assert response.status_code == 202, response.text
    from platform_backend.modules.delivery.suspension import require_mutable_data

    with s.service.repository.transaction() as records:
        for kind, identity in [
            ("resources", "dr_actual"),
            ("connections", "conn_actual"),
        ]:
            with pytest.raises(DomainError, match="suspended application"):
                require_mutable_data(records.connection, kind, identity)


@pytest.mark.parametrize("revision", [0, 1])
def test_legacy_active_configuration_revision_is_proven_by_original_plan(
    scenario, revision
):
    s = scenario
    from platform_backend.modules.delivery.repository import plans

    with s.service.repository.transaction(write=True) as records:
        current = records.environment(s.env)
        current["active"]["configurationRevision"] = None
        records.save_environment(current)
        original = records.one(jobs, "deploy_original")
        original["request"]["planId"] = "old_plan"
        records.save(jobs, original["id"], original)
        records.add(
            plans,
            "old_plan",
            dict(
                applicationId=s.app,
                environmentId=s.env,
                configurationRevision=revision,
                kind="deploy",
            ),
            application=s.app,
        )
    response = s.client.post(
        s.env_path + "/suspension-plans", json={"expectedRevision": 1}
    )
    assert response.status_code == (201 if revision == 0 else 409), response.text
    assert not s.events
