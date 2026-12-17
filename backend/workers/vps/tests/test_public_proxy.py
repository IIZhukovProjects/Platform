import json
import time

import pytest

from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.modules.traffic.tests.test_control import ADMIN
from platform_backend.modules.traffic.tests.test_control import setup as setup
from platform_backend.modules.traffic.tests.test_control import store as store
from platform_vps_worker import worker
from platform_vps_worker.traffic import schedule_certificates

from .test_public_proxy_e2e import certificate


def test_automatic_certificate_job_encrypts_and_distributes(setup, monkeypatch):
    service, spec = setup
    spec.routes[0].hostname = "api.example.test"
    pool = service.create(ADMIN, spec)
    store = service.repository.store
    cert, _expiry = certificate()
    calls = []

    def call(self, node, action, payload, context, step, **kw):
        calls.append((action, payload))
        if action == "public-certificate":
            return {"hostname": "api.example.test", **cert}
        return {"revision": payload["revision"], "ready": True}

    monkeypatch.setattr(AgentTasks, "call", call)
    assert worker.once(store, "test", lane="control")
    schedule_certificates(store)
    operation = service.repository.certificate_operation(pool.id)
    assert operation["status"] == "queued"
    assert worker.once(store, "test", lane="control")
    operation = service.repository.certificate_operation(pool.id)
    assert operation["status"] == "succeeded"
    assert cert["privateKey"] not in operation["result"]
    record = service.repository.certificate_records(pool.id)[0]
    assert "PRIVATE KEY" not in record["credential"]
    assert store.decrypt(record["credential"]) == cert
    assert worker.once(store, "test", lane="control")
    assert calls[-1][1]["certificates"]["api.example.test"] == cert
    assert service.certificates(ADMIN, pool.id)["domains"][0]["status"] == "ready"
    assert service.deployments(ADMIN, pool.id)[0].appliedRevision == 1
    schedule_certificates(store)
    assert service.repository.certificate_operation(pool.id)["id"] == operation["id"]
    # Advance the renewal conditions without changing the host/system clock.
    from sqlalchemy import update

    from platform_backend.modules.traffic.repository import certificates
    from platform_backend.modules.vps.repository import jobs

    cert, _expiry = certificate()
    with store.engine.begin() as connection:
        connection.execute(
            update(certificates)
            .where(certificates.c.pool_id == pool.id)
            .values(expires_at=time.time() + 86400)
        )
        connection.execute(
            update(jobs)
            .where(jobs.c.id == operation["id"])
            .values(created_at=time.time() - 7200)
        )
    schedule_certificates(store)
    renewal = service.repository.certificate_operation(pool.id)
    assert renewal["id"] != operation["id"] and renewal["status"] == "queued"
    assert worker.once(store, "test", lane="control")
    assert worker.once(store, "test", lane="control")
    assert calls[-1][1]["certificates"]["api.example.test"] == cert
    assert (
        store.decrypt(service.repository.certificate_records(pool.id)[0]["credential"])
        == cert
    )


def test_superseded_configuration_does_not_contact_agent(setup, monkeypatch):
    service, spec = setup
    pool = service.create(ADMIN, spec)
    service.update(ADMIN, pool.id, spec, 1)

    def forbidden(*a, **kw):
        pytest.fail("Superseded job contacted agent")

    monkeypatch.setattr(AgentTasks, "call", forbidden)
    assert worker.once(service.repository.store, "test", lane="control")
    jobs = service.repository.store.list_jobs()
    succeeded = [j for j in jobs if j["status"] == "succeeded"]
    assert json.loads(succeeded[0]["result"])["superseded"]


def test_runtime_observation_is_separate_from_deployment(setup, monkeypatch):
    service, spec = setup
    pool = service.create(ADMIN, spec)
    store = service.repository.store
    monkeypatch.setattr(
        AgentTasks,
        "call",
        lambda self, node, action, payload, *a, **kw: {
            "revision": payload["revision"],
            "ready": True,
        },
    )
    assert worker.once(store, "test", lane="control")

    class Client:
        def request(self, method, path):
            assert method == "GET" and path.endswith("/status")
            return {
                "state": "running",
                "revision": 1,
                "checkedAt": time.time(),
                "errorCode": None,
            }

        def close(self):
            pass

    monkeypatch.setattr("platform_vps_worker.traffic.agent_client", lambda *a: Client())
    service.repository.schedule_observations()
    assert worker.once(store, "test", lane="control")
    status = service.deployments(ADMIN, pool.id)[0]
    assert status.status == "succeeded" and status.runtimeStatus == "running"
    assert status.checkedAt and status.appliedRevision == 1
    service.repository.record_observation(
        "vps_one",
        pool.id,
        {"state": "running", "checkedAt": time.time() - 200, "errorCode": None},
    )
    assert service.deployments(ADMIN, pool.id)[0].runtimeStatus == "stale"
    service.repository.record_observation(
        "vps_one",
        pool.id,
        {"state": "running", "checkedAt": time.time(), "errorCode": None},
    )
    service.repository.schedule_observations()
    assert not worker.once(store, "test", lane="control")


def test_split_transfers_nodes_routes_and_existing_tls(setup, monkeypatch):
    from sqlalchemy import insert

    from platform_backend.modules.traffic.models import ProxyNode
    from platform_backend.modules.vps.repository import hosts

    service, spec = setup
    repo = service.repository
    store = repo.store
    with store.engine.begin() as connection:
        copy = {
            **store.host("vps_one"),
            "id": "vps_two",
            "name": "two",
            "mesh_ip": "10.77.0.2",
        }
        connection.execute(insert(hosts).values(copy))
    spec.nodes.append(ProxyNode(vpsId="vps_two", bindAddress="192.0.2.2"))
    spec.routes.append(
        spec.routes[0].model_copy(
            update={"id": "app", "hostname": "app.example.com", "tls": "disabled"}
        )
    )
    original = service.create(ADMIN, spec)
    tls, _ = certificate()
    repo.save_certificate(original.id, "api.example.com", tls, time.time() + 86400)
    calls = []

    def call(self, node, action, payload, context, step, **kw):
        calls.append(
            (
                node.vpsId,
                payload["poolId"],
                payload["enabled"],
                payload.get("certificates"),
            )
        )
        return {"revision": payload["revision"], "ready": True}

    monkeypatch.setattr(AgentTasks, "call", call)
    for _ in range(2):
        assert worker.once(store, "test", lane="control")
    result = service.split(
        ADMIN,
        original.id,
        original.revision,
        "Apps",
        "Platform",
        ["vps_two"],
        ["api.example.com"],
    )
    source, target = result["source"], result["target"]
    assert source.id == original.id
    assert [route.hostname for route in source.spec.routes] == ["app.example.com"]
    assert [route.hostname for route in target.spec.routes] == ["api.example.com"]
    assert repo.assignment("vps_two")["pool_id"] == target.id
    assert service.deployments(ADMIN, target.id)[0].appliedRevision is None
    for _ in range(2):
        assert worker.once(store, "test", lane="control")
    assert [action for action in calls[2:] if action[0] == "vps_two"] == [
        ("vps_two", source.id, False, None),
        ("vps_two", target.id, True, {"api.example.com": tls}),
    ]
    assert all(
        service.deployments(ADMIN, pool.id)[0].status == "succeeded"
        for pool in (source, target)
    )
