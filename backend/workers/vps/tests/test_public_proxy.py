# ruff: noqa: F401, F811
import json
import time
from types import SimpleNamespace

import pytest
from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.modules.traffic.repository import TrafficRepository
from platform_backend.modules.traffic.tests.test_control import ADMIN, setup, store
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
    from platform_backend.modules.traffic.repository import certificates
    from platform_backend.modules.vps.repository import jobs
    from sqlalchemy import update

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
