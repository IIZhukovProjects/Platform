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


from sqlalchemy.exc import OperationalError
from platform_backend.modules.vps.operation_errors import failure_details


class PostgreSQLFailure(Exception):
    def __init__(self, sqlstate=None, pgcode=None):
        super().__init__("database-secret-value")
        self.sqlstate = sqlstate
        self.pgcode = pgcode


def database_failure(code="40P01", **kwargs):
    return OperationalError("SELECT private_data WHERE token=:secret",
                            {"secret": "bound-secret-value"}, PostgreSQLFailure(code, **kwargs))


@pytest.mark.parametrize("code, phrase", [
    ("40P01", "deadlock"), ("40001", "serialize"),
    ("55P03", "lock"), ("57014", "canceled"), ("53300", "connection limit"),
])
def test_database_reason_is_typed_and_contains_no_sql_or_bindings(code, phrase):
    result = failure_result(database_failure(code))
    value = VpsPresenter(None).operation(job("OperationalError", result), steps=[], summary=True)
    assert value["error"]["details"] == {"exceptionType": "OperationalError", "sqlState": code}
    assert phrase in value["error"]["message"]
    assert "secret" not in json.dumps(value)
    assert "private_data" not in json.dumps(value)


@pytest.mark.parametrize("code", [None, "password=secret", "40P01\\nBearer token", ["40P01"]])
def test_invalid_sqlstate_is_not_logged_or_exported(code):
    result = failure_result(database_failure(code))
    assert failure_details(result) == {"exceptionType": "OperationalError"}
    assert "sqlState" not in json.dumps(result)


def test_legacy_pgcode_and_unknown_valid_state_are_preserved():
    result = failure_result(database_failure(None, pgcode="08006"))
    assert "connection failed" in failure_message("OperationalError", result)
    result = failure_result(database_failure("P0001"))
    assert failure_details(result)["sqlState"] == "P0001"
    assert "database operation failed" in failure_message("OperationalError", result)


def test_database_metadata_reaches_worker_log_operation_and_step(store, monkeypatch, caplog):
    from platform_vps_worker import worker
    operation = store.enqueue("vps_one", "internet.transport.dispatch", {}, "database-failure-context")
    def fail(*args):
        raise database_failure()
    monkeypatch.setattr(worker, "run_job", fail)
    assert worker.once(store, "test")
    record = store.get_job(operation["id"])
    value = VpsPresenter(store).operation(record)
    assert "deadlock" in value["error"]["message"]
    assert value["error"]["details"] == value["steps"][-1]["error"]["details"]
    assert value["error"]["details"]["sqlState"] == "40P01"
    log = next(x for x in caplog.records if "VPS operation attempt failed" in x.message)
    assert operation["id"] in log.message
    for token in ["kind=internet.transport.dispatch", "host_id=vps_one", "attempt=1", "sqlstate=40P01"]:
        assert token in log.message
    assert "test_operation_errors.py:fail:" in log.message
    assert "location=" in log.message
    assert log.exc_info is None
    assert "secret" not in log.message and "private_data" not in log.message


def test_stored_extra_database_fields_are_not_public():
    result = {"operationError": {"exceptionType": "OperationalError", "sqlState": "40P01",
                                  "statement": "private-sql", "params": {"token": "secret"}}}
    value = VpsPresenter(None).operation(job("OperationalError", result), steps=[], summary=True)
    assert "private-sql" not in json.dumps(value)
    assert "secret" not in json.dumps(value)
