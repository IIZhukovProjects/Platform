"""Behavioral boundaries for extensible worker dispatch and client ownership."""

import json

import pytest

from platform_backend.api.tests.support import store as store
from platform_backend.modules.vps.repository import update_agent
from platform_vps_worker import worker
from platform_vps_worker.dispatch import JobDefinition, JobDispatcher, create_dispatcher
from platform_vps_worker.jobs import AgentCommandFailure


class Connection:
    def __init__(self, result=None):
        self.calls = []
        self.closed = False
        self.result = result or {"status": "succeeded"}

    def request(self, method, path, data=None):
        self.calls.append((method, path, data))
        return dict(self.result)

    def close(self):
        self.closed = True


def job(kind, payload=None):
    return {
        "id": "op_test",
        "host_id": "vps_one",
        "kind": kind,
        "input": json.dumps(payload or {}),
    }


def test_custom_handler_can_be_added_without_changing_executor(store):
    class Handler:
        def __call__(self, store, task):
            return {"host": store.host(task["host_id"])["name"]}

    dispatcher = JobDispatcher({"custom.probe": JobDefinition(Handler())})
    assert dispatcher.execute(store, job("custom.probe")) == {"host": "one"}


@pytest.mark.parametrize(
    "kind,payload,path,body",
    [
        (
            "vps.command",
            {"argv": ["true"]},
            "/v1/commands",
            {"argv": ["true"], "commandId": "op_test"},
        ),
        (
            "vps.service-action",
            {"serviceName": "nginx", "action": "restart"},
            "/v1/services/nginx/actions",
            {"action": "restart", "commandId": "op_test"},
        ),
    ],
)
def test_command_routing_preserves_wire_contract_and_closes_client(
    store, kind, payload, path, body
):
    client = Connection()
    result = create_dispatcher(lambda *_: client).execute(store, job(kind, payload))
    assert result["status"] == "succeeded"
    assert client.calls == [("POST", path, body)]
    assert client.closed


@pytest.mark.parametrize("status", ["failed", "cancelled", "needs_attention"])
def test_command_failures_preserve_receipt_and_close_client(store, status):
    client = Connection({"status": status, "exitCode": 3})
    with pytest.raises(AgentCommandFailure) as error:
        create_dispatcher(lambda *_: client).execute(
            store, job("vps.command", {"argv": ["false"]})
        )
    assert error.value.status == status
    assert error.value.result["exitCode"] == 3
    assert client.closed


@pytest.mark.parametrize("unavailable", ["detached", "revoked"])
def test_registry_does_not_bypass_access_guards(store, unavailable):
    if unavailable == "detached":
        store.save_host("vps_one", status="detached")
    else:
        from platform_backend.modules.vps.service import ensure_agent

        ensure_agent(store, "vps_one")
        update_agent(store, "vps_one", status="revoked")

    def forbidden(*args):
        pytest.fail("Remote client must not be created")

    with pytest.raises(ValueError, match="detached|revoked"):
        create_dispatcher(forbidden).execute(store, job("vps.command"))


def test_unknown_operation_fails_before_accessing_host(store):
    task = job("agent.unsupported")
    task["host_id"] = "missing"
    with pytest.raises(ValueError, match="Unknown control operation"):
        create_dispatcher(lambda *_: pytest.fail("Unexpected connection")).execute(
            store, task
        )


def test_cancellation_returns_ack_without_polling(store):
    client = Connection({"status": "cancellation_requested"})
    result = create_dispatcher(lambda *_: client).execute(
        store, job("vps.cancel-command", {"commandId": "other"})
    )
    assert result["status"] == "cancellation_requested"
    assert client.calls == [("POST", "/v1/commands/other/cancel", {})]
    assert client.closed


def test_heartbeat_is_stopped_when_final_audit_fails(store, monkeypatch):
    store.enqueue("vps_one", "vps.command", {"argv": ["true"]}, "audit-failure")
    instances = []

    class Thread:
        def __init__(self, **kwargs):
            self.target = kwargs["target"]
            self.joined = False
            instances.append(self)

        def start(self):
            pass

        def join(self, timeout=None):
            self.joined = True

    monkeypatch.setattr(worker.threading, "Thread", Thread)
    monkeypatch.setattr(worker, "run_job", lambda *_: {"status": "succeeded"})

    def fail(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(worker.state, "audit", fail)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        worker.once(store, "test")
    assert instances and instances[0].joined
