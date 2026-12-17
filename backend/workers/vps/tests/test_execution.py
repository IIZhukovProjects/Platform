import json

from platform_backend.api.tests.support import api as api
from platform_backend.api.tests.support import bridge as bridge
from platform_backend.api.tests.support import store as store
from platform_vps_worker import worker


def test_worker_executes_real_agent_command_and_preserves_failure(api, store, bridge):
    import sys

    body = {"argv": [sys.executable, "-c", 'print("done")']}
    response = api.post(
        "/api/v1/vps/vps_one/commands", json=body, headers={"Idempotency-Key": "one"}
    )
    assert response.status_code == 202
    identity = response.json()["data"]["id"]
    assert worker.once(store, "worker")
    assert store.get_job(identity)["status"] == "succeeded"
    assert (
        api.get("/api/v1/vps/vps_one/commands/" + identity).json()["status"]
        == "succeeded"
    )
    assert (
        api.get("/api/v1/vps/vps_one/commands/" + identity + "/logs").json()["data"]
        == "done\n"
    )
    response = api.post(
        "/api/v1/vps/vps_one/commands",
        json={"argv": [sys.executable, "-c", "raise SystemExit(3)"]},
        headers={"Idempotency-Key": "two"},
    )
    failure = response.json()["data"]["id"]
    worker.once(store, "worker")
    assert store.get_job(failure)["status"] == "failed"
    assert json.loads(store.get_job(failure)["result"])["exitCode"] == 3


def test_failed_bootstrap_closes_running_substep_and_exposes_last_operation(
    api, store, monkeypatch
):
    from platform_backend.infrastructure.ssh import SSHError as BootstrapError

    def fail(*args, **kwargs):
        raise BootstrapError("injected")

    monkeypatch.setattr("platform_vps_worker.bootstrap.bootstrap_host", fail)
    job = store.enqueue("vps_one", "vps.onboard", {}, "failing-bootstrap")
    worker.once(store, "worker")
    operation = api.get("/api/v1/operations/" + job["id"]).json()["entities"][
        "operations"
    ][job["id"]]
    assert operation["status"] == "needs_attention"
    assert not any((step["status"] == "running" for step in operation["steps"]))
    assert (
        operation["progress"]["completedSteps"] == operation["progress"]["totalSteps"]
    )
    host = api.get("/api/v1/vps/vps_one").json()["entities"]["vps"]["vps_one"]
    assert host["lastOperationId"] == job["id"]
