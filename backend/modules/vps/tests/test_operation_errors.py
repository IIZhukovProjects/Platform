"""Public operations explain failures without leaking exception payloads."""
import json
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.operation_errors import failure_result, failure_message, FALLBACK
from platform_backend.api.vps.presenters import VpsPresenter
from platform_backend.modules.vps.state_repository import collapse_steps


def job(code, result):
    return dict(id="op_test", kind="internet.wg-forward.dispatch", host_id="vps_fi",
                status="needs_attention", created_at=100, updated_at=110, fence=1,
                error=code, result=json.dumps(result), lease_until=0)


@pytest.mark.parametrize("summary", [False, True])
def test_operation_and_summary_include_stored_public_reason(summary):
    reason = "WG forward dispatch view expired; issue a fresh sequence"
    result = failure_result(DomainError("conflict", reason))
    value = VpsPresenter(None).operation(job("DomainError", result), steps=[], summary=summary)
    assert value["error"]["message"] == reason
    assert value["error"]["code"] == "DomainError"
    assert not value["error"]["retryable"]
    if summary:
        assert value["result"] == {}


def test_historical_channel_failure_has_actionable_reason_without_receipt():
    value = VpsPresenter(None).operation(job("AgentControlUnavailable", {}), steps=[])
    assert "management channel" in value["error"]["message"]


@pytest.mark.parametrize("error", [RuntimeError("Authorization: Bearer private-token"),
    DomainError("conflict", "privateKey=private-value"),
    DomainError("conflict", "WG forward dispatch view expired; issue a fresh sequence private-value")])
def test_unknown_exception_payload_is_never_public(error):
    result = failure_result(error)
    assert result == {}
    assert failure_message(type(error).__name__, result) == FALLBACK


def test_step_and_operation_use_same_public_reason():
    reason = "Native WG forwarding action did not confirm"
    result = failure_result(DomainError("unavailable", reason))
    events = [dict(id="s", step_key="internet.wg-forward.dispatch", attempt=1,
                   status="failed", created_at=110,
                   details=json.dumps(dict(code="DomainError", message=reason)))]
    step = collapse_steps(events)[0]
    operation = VpsPresenter(None).operation(job("DomainError", result), steps=[step])
    assert step["error"]["message"] == operation["error"]["message"] == reason


def test_untrusted_stored_error_text_is_not_exposed():
    value = VpsPresenter(None).operation(job("DomainError", {"operationError": {"message": "secret-value"}}), steps=[])
    assert value["error"]["message"] == FALLBACK


@pytest.mark.parametrize("result", [[], {"operationError": {"message": []}}, {"operationError": None}])
def test_malformed_stored_result_keeps_safe_fallback(result):
    assert failure_message("DomainError", result) == FALLBACK


def test_worker_preserves_public_reason_in_operation_and_step(store, monkeypatch):
    from platform_vps_worker import worker
    reason = "WG forward dispatch view expired; issue a fresh sequence"
    operation = store.enqueue("vps_one", "internet.wg-forward.dispatch", {}, "public-failure-reason")
    def fail(*args):
        raise DomainError("conflict", reason)
    monkeypatch.setattr(worker, "run_job", fail)
    assert worker.once(store, "test")
    record = store.get_job(operation["id"])
    value = VpsPresenter(store).operation(record)
    assert value["error"]["message"] == reason
    assert value["steps"][-1]["error"]["message"] == reason
    assert record["status"] == "needs_attention"


from platform_backend.modules.vps.tests.support import store as store
