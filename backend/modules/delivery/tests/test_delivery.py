"""Delivery invariants exercised without infrastructure or GitHub credentials."""

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from platform_backend.app import create_app
from platform_backend.common.errors import DomainError
from platform_backend.modules.delivery.contracts import Manifest
from platform_backend.modules.delivery.planning import Capacity, placement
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
