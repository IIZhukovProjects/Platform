"""Delivery invariants exercised without infrastructure or GitHub credentials."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from platform_backend.app import create_app
from platform_backend.common.errors import DomainError
from platform_backend.modules.delivery.contracts import (
    ActiveEnvironment,
    Endpoint,
    Gateway,
    Manifest,
    Plan,
    ReplicaPlacement,
    WorkloadResources,
)
from platform_backend.modules.delivery.planning import Capacity, placement
from platform_backend.modules.delivery.repository import jobs
from platform_backend.modules.delivery.rollout import Rollout, instance_id
from platform_backend.modules.delivery.worker import DeliveryWorker
from platform_backend.modules.vps.repository import Store
from platform_backend.settings import Settings


def manifest():
    return Manifest.model_validate(
        {
            "apiVersion": "platform.iizhukov.dev/v1alpha1",
            "components": {
                "frontend": {
                    "key": "frontend",
                    "kind": "app",
                    "manifestPath": "apps/frontend/app.yaml",
                    "httpPort": 8080,
                    "readiness": "/readyz",
                    "image": {
                        "reference": "registry.internal/app/frontend@sha256:"
                        + "a" * 64,
                        "architecture": "amd64",
                    },
                }
            },
            "environments": {
                "test": {
                    "enabled": True,
                    "strategy": "rolling",
                    "workloads": {
                        "frontend": {
                            "instances": 4,
                            "placement": {"machines": 2, "datacenters": 2},
                        }
                    },
                    "variables": {"frontend": {}},
                }
            },
            "resources": {},
        }
    )


class Source:
    def __init__(self):
        self.commit = "a" * 40
        self.calls = 0

    def resolve(self, repository):
        self.calls += 1
        return self.commit


class Dependencies:
    epoch = 1

    def validate_settings(self, *args):
        pass

    def inspect(self, *args):
        return (
            [
                Capacity("one", "dc-1", "amd64", 2, 2**30),
                Capacity("two", "dc-2", "amd64", 2, 2**30),
            ],
            self.epoch,
        )


class Runner:
    def __init__(self):
        self.commits = []

    def build(self, operation, snapshot, step):
        with step("build"):
            self.commits.append(snapshot["commitSha"])
        return manifest(), {"codegenVersion": "0.2.0.dev9"}


@pytest.fixture
def api(tmp_path):
    config = Settings(state_dir=tmp_path, encryption_key=Fernet.generate_key().decode())
    app = create_app(store=Store(config=config), token="delivery-control-token")
    delivery = app.state.delivery
    provider = delivery.source.provider
    delivery.source = Source()
    delivery.source.provider = provider
    delivery.dependencies = Dependencies()
    runner = Runner()
    worker = DeliveryWorker(delivery, app.state.identity.repository, runner, None)
    with TestClient(
        app, headers={"Authorization": "Bearer delivery-control-token"}
    ) as client:
        project = client.post("/api/v1/projects", json={"name": "Delivery"}).json()
        application = client.post(
            f"/api/v1/projects/{project['id']}/applications",
            json={
                "name": "Demo",
                "repository": {
                    "provider": "github",
                    "url": "https://github.com/example/demo",
                },
                "environments": ["test"],
            },
        ).json()
        path = f"/api/v1/applications/{application['id']}"
        environment = client.get(path + "/environments").json()[0]
        yield (
            client,
            delivery,
            worker,
            runner,
            path,
            path + "/environments/" + environment["id"],
        )


def test_build_snapshot_plan_and_confirmation(api):
    client, delivery, worker, runner, app, env = api
    request = {"Idempotency-Key": "build-one"}
    queued = client.post(app + "/builds", headers=request)
    assert queued.status_code == 202, queued.text
    delivery.source.commit = "b" * 40
    assert (
        client.post(app + "/builds", headers=request).json()["id"]
        == queued.json()["id"]
    )
    assert delivery.source.calls == 1
    assert worker.tick()
    assert runner.commits == ["a" * 40]
    detail = client.get(app + "/delivery").json()
    assert detail["operations"][0]["status"] == "succeeded", detail
    release = detail["releases"][0]
    assert release["commitSha"] == "a" * 40
    assert client.get(app + "/services").json()[0]["key"] == "frontend"
    assert (
        client.put(
            env + "/delivery-configuration",
            json={"expectedRevision": 0, "configuration": {"hosts": ["one", "two"]}},
        ).status_code
        == 200
    )
    plan = client.post(
        env + "/deployment-plans", json={"releaseId": release["id"]}
    ).json()
    assert not plan["errors"], plan
    assert {p["vpsId"] for p in plan["placement"]} == {"one", "two"}
    assert sorted(p["ordinal"] for p in plan["placement"]) == list(range(4))
    delivery.dependencies.epoch += 1
    request = {"Idempotency-Key": "deployment-one"}
    assert (
        client.post(
            env + "/deployments", headers=request, json={"planId": plan["id"]}
        ).status_code
        == 412
    )
    plan = client.post(
        env + "/deployment-plans", json={"releaseId": release["id"]}
    ).json()
    operation = client.post(
        env + "/deployments", headers=request, json={"planId": plan["id"]}
    )
    assert operation.status_code == 202, operation.text
    assert (
        client.post(
            env + "/deployments", headers=request, json={"planId": plan["id"]}
        ).json()["id"]
        == operation.json()["id"]
    )
    assert (
        client.post(
            env + "/deployments",
            headers={"Idempotency-Key": "second"},
            json={"planId": plan["id"]},
        ).status_code
        == 409
    )


def test_placement_rejects_missing_second_datacenter():
    spec = manifest()
    hosts = [
        Capacity("one", "dc-1", "amd64", 2, 2**30),
        Capacity("two", "dc-1", "amd64", 2, 2**30),
    ]
    with pytest.raises(DomainError, match="datacenters"):
        placement(spec, spec.environments["test"], hosts)


def test_placement_uses_one_surge_and_selects_another_host():
    spec = manifest()
    declared = spec.environments["test"]
    workload = declared.workloads["frontend"]
    workload.instances = 2
    workload.placement.machines = workload.placement.datacenters = 1
    workload.resources = WorkloadResources(cpuCores=0.25, memoryMiB=128, diskMiB=256)
    image = spec.components["frontend"].image
    old = [
        Endpoint(
            id=f"old-{i}",
            component="frontend",
            serviceId="frontend",
            vpsId="one",
            ip="10.79.0.4",
            port=30000 + i,
            releaseId="release",
            image=image,
            resources=workload.resources,
        )
        for i in range(2)
    ]
    mib = 2**20
    one = Capacity("one", "zone-a", "amd64", 0.25, 128 * mib, 512 * mib)
    two = Capacity("two", "zone-b", "amd64", 0.50, 256 * mib, 512 * mib)
    replicas, quotas = placement(
        spec, declared, [one, two], old, include_reservations=True
    )
    assert [(p.vpsId, p.replaces) for p in replicas] == [
        ("one", "old-0"),
        ("one", "old-1"),
    ]
    assert quotas == {"one": {"cpu": 0.25, "memory": 128 * mib, "disk": 512 * mib}}
    one.memory -= mib
    assert {p.vpsId for p in placement(spec, declared, [one, two], old)} == {"two"}
    two.memory -= mib
    with pytest.raises(DomainError, match="insufficient VPS quotas"):
        placement(spec, declared, [one, two], old)


def test_recovery_api_is_idempotent_and_preserves_fence(api):
    client, delivery, worker, _, app, env = api
    assert (
        client.post(
            app + "/builds", headers={"Idempotency-Key": "recovery-build"}
        ).status_code
        == 202
    )
    assert worker.tick()
    release = client.get(app + "/delivery").json()["releases"][0]
    config = {"expectedRevision": 0, "configuration": {"hosts": ["one", "two"]}}
    assert client.put(env + "/delivery-configuration", json=config).status_code == 200
    plan = client.post(
        env + "/deployment-plans", json={"releaseId": release["id"]}
    ).json()
    operation = client.post(
        env + "/deployments",
        headers={"Idempotency-Key": "deploy"},
        json={"planId": plan["id"]},
    ).json()
    path = app + "/delivery/operations/" + operation["id"] + "/recovery"
    assert client.post(path, headers={"Idempotency-Key": "recover"}).status_code == 409
    with delivery.repository.transaction(write=True) as records:
        operation["status"] = "needs_attention"
        records.save(jobs, operation["id"], operation, status="needs_attention")
        state = records.environment(plan["environmentId"])
        state["needsAttention"] = True
        records.save_environment(state)
    response = client.post(path, headers={"Idempotency-Key": "recover"})
    assert response.status_code == 202
    queued = response.json()
    assert queued["sequence"] == operation["sequence"] + 1
    assert (
        client.post(path, headers={"Idempotency-Key": "recover"}).json()["id"]
        == queued["id"]
    )
    assert client.post(path, headers={"Idempotency-Key": "another"}).status_code == 409
    with delivery.repository.transaction() as records:
        assert records.environment(plan["environmentId"])["pendingReservations"]


def test_compensation_republishes_restarted_replica_port():
    spec = manifest()
    component = spec.components["frontend"]
    original = {"id": "new-deployment", "steps": []}
    previous = ActiveEnvironment(
        releaseId="previous-release",
        deploymentId="previous-deployment",
        gateway=Gateway(vpsId="one", ip="10.79.0.4", port=32000),
        instances=[
            Endpoint(
                id="old-instance",
                component="frontend",
                serviceId="frontend",
                vpsId="one",
                ip="10.79.0.4",
                port=32100,
                releaseId="previous-release",
                image=component.image,
            )
        ],
    )
    candidate = previous.instances[0].model_copy(
        update={
            "id": instance_id(original, "frontend", 0),
            "port": 32101,
        }
    )
    original["steps"] = [
        {
            "name": "start/frontend/0",
            "status": "succeeded",
            "result": candidate.model_dump(),
        },
        {"name": "route-replica/frontend/0", "status": "succeeded"},
        {
            "name": "retire/old-instance",
            "status": "succeeded",
            "request": {"containerPort": 8080},
        },
    ]
    plan = Plan(
        id="plan",
        applicationId="app",
        environmentId="env",
        releaseId="new-release",
        baseRevision=1,
        configurationRevision=1,
        fingerprint="input",
        previous=previous,
        placement=[
            ReplicaPlacement(
                component="frontend", vpsId="one", ordinal=0, replaces="old-instance"
            )
        ],
        services={"frontend": "frontend"},
        errors=[],
        expiresAt=0,
    )
    calls = []
    active = []

    @contextmanager
    def step(name):
        yield {}

    def agent_call(operation, identity, host, action, payload, check, **kwargs):
        calls.append((action, identity))
        return {"ip": "10.79.0.4", "port": 32200}

    context = SimpleNamespace(
        operation={"id": "recovery"},
        step=step,
        check=lambda: None,
        activate=active.append,
        service=SimpleNamespace(
            dependencies=SimpleNamespace(revoke=lambda *args: None)
        ),
    )
    rollout = Rollout(
        None,
        SimpleNamespace(
            call=agent_call, ready=lambda url, check: calls.append(("ready", url))
        ),
        SimpleNamespace(
            gateway=lambda op, env, host, eps, check, suffix: calls.append(
                ("route", [e.port for e in eps])
            )
        ),
    )
    assert rollout.compensate(
        context,
        SimpleNamespace(id="app"),
        SimpleNamespace(id="env"),
        plan,
        original,
        spec,
    )
    assert calls == [
        ("restore", "old-instance"),
        ("ready", "http://10.79.0.4:32200/readyz"),
        ("route", [32200]),
        ("stop", candidate.id),
        ("route", [32200]),
    ]
    assert active[0].instances[0].port == 32200


def test_cache_promotion_happens_after_commit_and_failure_preserves_generation(api, monkeypatch):
    client, delivery, worker, runner, app, env = api
    events = []
    original = runner.build

    class Cache:
        def restore(self, generation, previous):
            events.append(("restore", generation, bool(previous)))

        def close(self, generation):
            with delivery.repository.transaction() as records:
                committed, previous = records.latest_cache_release(app.split("/")[-1])
            events.append(("close", generation, committed))

    monkeypatch.setattr(runner, "build_cache", lambda project, job: Cache(), raising=False)

    def build(operation, snapshot, step, *, cache):
        if len(events) == 3:
            raise DomainError("unavailable", "Failed test build")
        return original(operation, snapshot, step)

    monkeypatch.setattr(runner, "build", build)
    for index in range(3):
        queued = client.post(app + "/builds", headers={"Idempotency-Key": f"cache-build-{index}"})
        assert queued.status_code == 202
        assert worker.tick()
    assert events == [
        ("restore", 0, False), ("close", 1, 1),
        ("restore", 1, True), ("close", None, 1),
        ("restore", 1, True), ("close", 2, 2),
    ]
