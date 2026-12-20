"""Closing delivery failures preserves the journal and the running environment."""

import pytest
from sqlalchemy import select

from platform_backend.common.errors import DomainError
from platform_backend.modules.delivery.repository import jobs
from platform_backend.modules.identity.permissions import Principal

from .test_delivery import api as api


@pytest.mark.parametrize("kind", ["build", "deploy", "rollback"])
def test_failed_operation_is_cancelled_in_place(api, kind):
    client, service, _, _, path, env_path = api
    app_id, env_id = path.rsplit("/", 1)[1], env_path.rsplit("/", 1)[1]
    app = service.catalog.one("applications", app_id)
    with service.repository.transaction(write=True) as records:
        environment = records.environment(env_id)
        operation = records.queue(
            app_id, "builder", kind, {}, "failure", None if kind == "build" else env_id
        )
        operation.update(
            status="failed",
            error="Build or rollout error",
            finishedAt=123,
            steps=[{"name": "check", "status": "failed", "stepId": "step-failed"}],
        )
        records.save(jobs, operation["id"], operation, status="failed")
    lookup = path + "/delivery/operations/" + operation["id"]
    viewer = Principal(
        "viewer", False, (("project", app.projectId, ("application.read",)),)
    )
    assert service.operation(viewer, app_id, operation["id"])["canCancel"] is False
    with pytest.raises(DomainError, match="Permission denied"):
        service.cancel_failed(viewer, app_id, operation["id"])
    assert client.get(lookup).json()["canCancel"] is True
    assert client.get("/api/v1/deployments").json()["deliveries"][app_id]["operations"][
        0
    ]["canCancel"]
    response = client.post(lookup + "/cancel")
    assert response.status_code == 200 and response.json()["status"] == "cancelled"
    assert response.headers["X-Platform-Operation-Id"] == operation["id"]
    saved = client.get(lookup).json()
    assert saved["canCancel"] is False
    assert saved["cancelledBy"] == "service:control"
    assert saved["error"] == operation["error"]
    assert saved["steps"] == operation["steps"]
    assert saved["finishedAt"] == 123
    assert client.post(lookup + "/cancel").json() == response.json()
    assert client.get(lookup).json()["cancelledAt"] == saved["cancelledAt"]
    with service.repository.transaction() as records:
        assert records.environment(env_id) == environment
        assert (
            records.connection.scalar(
                select(jobs.c.status).where(jobs.c.id == operation["id"])
            )
            == "cancelled"
        )


@pytest.mark.parametrize(
    ("kind", "status", "blocked"),
    [
        ("build", "running", False),
        ("deploy", "needs_attention", True),
        ("deploy", "failed", True),
        ("suspend", "failed", False),
    ],
)
def test_cancel_refuses_nonterminal_or_unreconciled_operations(
    api, kind, status, blocked
):
    client, service, _, _, path, env_path = api
    app_id, env_id = path.rsplit("/", 1)[1], env_path.rsplit("/", 1)[1]
    with service.repository.transaction(write=True) as records:
        operation = records.queue(app_id, "builder", kind, {}, "failure", env_id)
        operation["status"] = status
        records.save(jobs, operation["id"], operation, status=status)
        if blocked:
            state = records.environment(env_id)
            state.update(operationId=operation["id"], needsAttention=True)
            records.save_environment(state)
    lookup = path + "/delivery/operations/" + operation["id"]
    assert client.get(lookup).json()["canCancel"] is False
    assert client.post(lookup + "/cancel").status_code == 409
    assert client.get(lookup).json()["status"] == status
