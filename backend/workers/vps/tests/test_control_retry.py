"""Management retries retain the original scoped permission and native ID."""

import json

import httpx
import pytest

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import ReceiptWaitExpired
from platform_backend.infrastructure.vps.endpoints import AgentControlUnavailable
from platform_vps_worker.control import apply_control, control_retry_delay


class Permission:
    def __init__(self, expiry=2000, denied=False):
        self.expiry, self.denied = expiry, denied

    def authorize_job(self, job):
        if self.denied:
            raise DomainError("forbidden", "permission changed")
        return {"expiresAt": self.expiry}


@pytest.mark.parametrize(
    "error",
    [
        ReceiptWaitExpired("lost reply"),
        AgentControlUnavailable("hop down"),
        httpx.ConnectError("offline"),
    ],
)
def test_current_control_permission_retries_past_three_attempts_without_extension(
    error,
):
    permission = Permission()
    job = {"id": "same-job", "kind": "agent.control.apply", "fence": 7}
    assert (
        control_retry_delay(None, job, error, service=permission, clock=lambda: 1000)
        == 30
    )
    assert permission.expiry == 2000 and job["id"] == "same-job"


@pytest.mark.parametrize(
    "expiry", [999, 1000, 1015, float("nan"), float("inf"), None, "2000", True]
)
def test_expired_or_invalid_permission_never_retries(expiry):
    assert (
        control_retry_delay(
            None,
            {"kind": "agent.control.apply", "fence": 1},
            AgentControlUnavailable("down"),
            service=Permission(expiry),
            clock=lambda: 1000,
        )
        is None
    )


def test_retry_delay_leaves_time_before_original_expiry():
    assert (
        control_retry_delay(
            None,
            {"kind": "agent.control.apply", "fence": 9},
            ReceiptWaitExpired("pending"),
            service=Permission(1020),
            clock=lambda: 1000,
        )
        == 5
    )


def test_revocation_supersession_and_other_operations_remain_terminal():
    job = {"kind": "agent.control.apply", "fence": 1}
    assert (
        control_retry_delay(
            None, job, ReceiptWaitExpired("pending"), service=Permission(denied=True)
        )
        is None
    )
    assert (
        control_retry_delay(None, job, ValueError("bad identity"), service=Permission())
        is None
    )
    assert (
        control_retry_delay(
            None,
            {**job, "kind": "internet.transport.dispatch"},
            ReceiptWaitExpired("pending"),
        )
        is None
    )


def test_lost_native_post_is_observed_on_retry_without_a_second_post():
    command = {
        "nodeId": "foreign",
        "routeId": "route",
        "revision": 7,
        "incarnation": 1,
        "active": True,
        "expiresAt": 2000,
    }
    receipt = {**command, "status": "configured"}

    class Service:
        def authorize_job(self, job, read_key=False):
            return command.copy()

    calls = []
    accepted = {}

    class Agent:
        def request(self, method, path, body=None):
            calls.append((method, path, body))
            if path.endswith("/capabilities"):
                return {"version": 1, "features": ["internet-control-v1"]}
            if method == "GET":
                if path in accepted:
                    return accepted[path]
                error = RuntimeError("absent")
                error.status_code = 404
                raise error
            accepted["/v1/data/tasks/" + body["taskId"]] = {
                "status": "succeeded",
                "result": receipt,
            }
            raise httpx.ReadTimeout("accepted, reply lost")

        def close(self):
            pass

    job = {"id": "immutable", "kind": "agent.control.apply", "fence": 1}
    with pytest.raises(ReceiptWaitExpired):
        apply_control(None, job, service=Service(), client_factory=lambda _: Agent())
    assert (
        control_retry_delay(
            None,
            job,
            ReceiptWaitExpired("pending"),
            service=Permission(),
            clock=lambda: 1000,
        )
        > 0
    )
    result = apply_control(
        None, {**job, "fence": 2}, service=Service(), client_factory=lambda _: Agent()
    )
    assert result == {"receipt": receipt}
    assert sum(method == "POST" for method, _, _ in calls) == 1
    sent = next(body for method, _, body in calls if method == "POST")
    assert sent["fence"] == 7 and json.loads(sent["payload"])["expiresAt"] == 2000
