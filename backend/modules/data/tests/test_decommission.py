"""A failed agent task and a lost reply require different recovery paths."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from platform_backend.api.data.infrastructure import create_infrastructure_router
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.modules.data.infra_worker import InfrastructureWorker
from platform_backend.modules.data.tests.test_infrastructure import ADMIN, setup, store
from platform_backend.modules.data.tests.test_placement_ports import single


def run_apply(service, cluster, request, status):
    plan = service.plan(ADMIN, cluster.id, request)
    job = service.apply(ADMIN, plan.id, plan.revision, plan.specHash, "apply")
    agent = AgentTasks(service.store)
    agent.client = Mock()
    agent.client.return_value.request.side_effect = [
        {"version": 1}, {"status": status, "result": {}}
    ]
    provisioner = Mock()
    provisioner.apply.side_effect = lambda ctx: agent.call(
        plan.assignments[0], "apply", {}, ctx, "apply"
    )
    worker = InfrastructureWorker(service, lambda _: ADMIN, provisioner, Mock())
    assert worker._execute(service.repository.claim("worker"))
    agent.client.return_value.close.assert_called_once()
    return service.job(ADMIN, job.id)


def test_failed_single_apply_allows_one_cleanup(setup):
    service, cluster, request, _ = single(setup)
    assert run_apply(service, cluster, request, "failed").status == "failed"

    def deactivate(key):
        return service.decommission(ADMIN, cluster.id, 2, cluster.name, False, key)

    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = list(pool.map(deactivate, ["first", "second", "third"]))
    assert len({j.id for j in jobs}) == 1
    assert service.repository.claim("worker")["id"] == jobs[0].id
    assert deactivate("again").status == "running"
    with pytest.raises(DomainError, match="already in progress"):
        service.decommission(ADMIN, cluster.id, 2, cluster.name, True, "different")
    with pytest.raises(DomainError, match="revision"):
        service.decommission(ADMIN, cluster.id, 1, cluster.name, False, "stale")
    with service.repository.transaction() as records:
        assert len(records.jobs(cluster_id=cluster.id)) == 2
        assert records.catalog.one("clusters", cluster.id).generation == 2
        assert not service.store.decrypt(records.job(jobs[0].id)["request"])["deleteData"]


@pytest.mark.parametrize("ha", [True, False])
def test_uncertain_job_returns_receipt_without_queueing(setup, ha):
    service, cluster, request, _ = single(setup)
    if ha:
        service, _, cluster, _, request, *_ = setup
    job = run_apply(service, cluster, request, "failed" if ha else "outcome-unknown")
    assert job.status == "outcome-unknown"
    app = FastAPI()

    @app.middleware("http")
    async def principal(request: Request, call_next):
        request.state.principal = ADMIN
        return await call_next(request)

    app.include_router(create_infrastructure_router(service))
    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/data-clusters/{cluster.id}/decommission",
            headers={"If-Match": '"2"', "Idempotency-Key": "cleanup"},
            json={"confirmName": cluster.name, "deleteData": False},
        )
    assert response.status_code == 409
    assert response.json()["error"]["operationId"] == job.id
    with service.repository.transaction() as records:
        assert len(records.jobs(cluster_id=cluster.id)) == 1
    service.resolve(ADMIN, job.id, cluster.name)
    assert service.decommission(ADMIN, cluster.id, 2, cluster.name, False, "cleanup").status == "queued"
