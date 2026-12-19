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
    operation = store.enqueue("vps_one", "custom.diagnostic", {}, "database-failure-context")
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
    for token in ["kind=custom.diagnostic", "host_id=vps_one", "attempt=1", "sqlstate=40P01"]:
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


@pytest.mark.parametrize("kind", ["internet.transport.dispatch", "internet.relay.dispatch",
                                  "internet.wg-forward.dispatch", "agent.control.apply"])
@pytest.mark.parametrize("code", ["40P01", "40001", "55P03", "57014", "08006"])
def test_only_durable_native_dispatches_retry_known_temporary_database_failure(kind, code):
    from platform_vps_worker.worker import database_retry_delay
    assert database_retry_delay({"kind": kind, "fence": 1}, database_failure(code)) == 2
    assert database_retry_delay({"kind": kind, "fence": 2}, database_failure(code)) == 4
    assert database_retry_delay({"kind": kind, "fence": 3}, database_failure(code)) is None


@pytest.mark.parametrize("kind,code", [("vps.command", "40P01"), ("vps.upgrade-agent", "40P01"),
    ("internet.transport.dispatch", None), ("internet.transport.dispatch", "28P01"),
    ("internet.transport.dispatch", "23505")])
def test_unsafe_or_unclassified_database_failures_are_not_retried(kind, code):
    from platform_vps_worker.worker import database_retry_delay
    assert database_retry_delay({"kind": kind, "fence": 1}, database_failure(code)) is None


def test_transient_database_retry_keeps_exact_operation_and_input(store, monkeypatch):
    from platform_vps_worker import worker
    operation = store.enqueue("vps_one", "internet.transport.dispatch", {"batchId": "immutable"}, "db-same-task")
    attempts = []
    delays = []
    retry = store.retry
    def immediately(job, delay, error):
        delays.append(delay)
        return retry(job, 0, error)
    def run(_, job):
        attempts.append((job["id"], job["input"], job["fence"]))
        if len(attempts) == 1:
            raise database_failure()
        return {"receipt": {"status": "configured"}}
    monkeypatch.setattr(store, "retry", immediately)
    monkeypatch.setattr(worker, "run_job", run)
    assert worker.once(store, "test")
    queued = store.get_job(operation["id"])
    assert queued["status"] == "queued" and queued["error"] == "DATABASE_TRANSIENT_RETRY"
    step = VpsPresenter(store).operation(queued)["steps"][-1]
    assert step["error"]["details"]["sqlState"] == "40P01"
    assert worker.once(store, "test")
    final = store.get_job(operation["id"])
    assert final["status"] == "succeeded"
    assert delays == [2]
    assert attempts[0][:2] == attempts[1][:2] and [a[2] for a in attempts] == [1, 2]


def test_transient_database_retry_stops_after_three_attempts(store, monkeypatch):
    from platform_vps_worker import worker
    operation = store.enqueue("vps_one", "internet.transport.dispatch", {}, "db-bounded-retry")
    retry = store.retry
    monkeypatch.setattr(store, "retry", lambda job, delay, error: retry(job, 0, error))
    def fail(*args):
        raise database_failure()
    monkeypatch.setattr(worker, "run_job", fail)
    for _ in range(3):
        assert worker.once(store, "test")
    final = store.get_job(operation["id"])
    assert final["status"] == "needs_attention" and final["fence"] == 3
    assert failure_details(json.loads(final["result"]))["sqlState"] == "40P01"
    assert not worker.once(store, "test")


@pytest.mark.parametrize("revoke_before_retry", [False, True])
def test_database_failure_after_native_success_observes_same_task_without_second_post(store, monkeypatch, revoke_before_retry):
    from copy import deepcopy
    from types import SimpleNamespace
    from platform_vps_worker import worker
    from platform_vps_worker.transport import dispatch_transport
    operation = store.enqueue("vps_one", "internet.transport.dispatch", {}, "db-after-native-ack")
    authority = {"nodeId": "vps_one", "allocation": {"id": "link_immutable"},
                 "generation": 1, "sequence": 7}
    tasks = {}
    posts = []
    service = SimpleNamespace(acks=0, revoked=False)
    def authorize(job, read_keys=False):
        if service.revoked:
            raise DomainError("forbidden", "Transport controller authority was revoked or superseded")
        return SimpleNamespace(authority=deepcopy(authority), operation="configure",
                               command={"operation": "configure", "immutable": "payload"})
    def acknowledge(job, result):
        service.acks += 1
        if service.acks == 1:
            raise database_failure()
        return {"receipt": result}
    service.authorize_job = authorize
    service.acknowledge = acknowledge
    class Missing(Exception):
        status_code = 404
    class Native:
        def request(self, method, path, body=None):
            if path.endswith("/capabilities"):
                return {"version": 1, "features": ["internet-transport-v1"]}
            if method == "GET":
                identity = path.rsplit("/", 1)[-1]
                if identity not in tasks:
                    raise Missing()
                return deepcopy(tasks[identity])
            posts.append(deepcopy(body))
            result = {"taskId": body["taskId"], "status": "succeeded", "result": {"status": "configured"}}
            tasks[body["taskId"]] = result
            return deepcopy(result)
        def close(self):
            pass
    retry = store.retry
    monkeypatch.setattr(store, "retry", lambda job, delay, error: retry(job, 0, error))
    monkeypatch.setattr(worker, "run_job", lambda store, job: dispatch_transport(
        store, job, service=service, client_factory=lambda node: Native(), pause=lambda _: None))
    assert worker.once(store, "test")
    assert store.get_job(operation["id"])["status"] == "queued"
    assert len(posts) == 1
    service.revoked = revoke_before_retry
    assert worker.once(store, "test")
    final = store.get_job(operation["id"])
    assert len(posts) == 1
    if revoke_before_retry:
        assert final["status"] == "needs_attention" and service.acks == 1
    else:
        assert final["status"] == "succeeded" and service.acks == 2
