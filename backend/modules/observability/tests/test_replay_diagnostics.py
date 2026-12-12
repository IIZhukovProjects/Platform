"""Bounded replay diagnostics with wire-format synthetic HTTP responses."""

from http.client import HTTPResponse
from io import BytesIO
import logging
import sqlite3
from threading import Event

import pytest

from platform_backend.modules.observability import otlp_gateway as gateway
from platform_backend.modules.observability.otlp_journal import Journal, REPLAY_LOG, ReplayHTTP

TENANT = "fixture-private-tenant"
BODY = b"fixture-private-receipt"
UPSTREAM_BODY = b"fixture-private-upstream-response"
ROUTE = "/loki/write"


def fixed_response(status, body):
    return (
        f"HTTP/1.1 {status} Fixture\r\nContent-Type: text/plain\r\n"
        f"Content-Length: {len(body)}\r\n\r\n".encode() + body
    )


def set_upstream(monkeypatch, response_bytes):
    class Wire:
        def makefile(self, mode):
            assert mode == "rb"
            return BytesIO(response_bytes)

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("loki", 3100, 8)

        def request(self, method, path, data, headers):
            assert (method, path, data) == ("POST", "/loki/api/v1/push", BODY)
            assert headers["X-Scope-OrgID"] == TENANT

        def getresponse(self):
            if response_bytes is None:
                raise TimeoutError("fixture-private-transport-error")
            response = HTTPResponse(Wire())
            response.begin()
            return response

        def close(self):
            pass

    monkeypatch.setattr(gateway, "HTTPConnection", Connection)


def assert_private_values_absent(log, identity=None):
    for value in (TENANT, BODY.decode(), UPSTREAM_BODY.decode(), "fixture-private-"):
        assert value not in log
    if identity is not None:
        assert identity not in log


@pytest.mark.parametrize("response_bytes,raw,status,normalization", [
    (fixed_response(400, UPSTREAM_BODY * 4_000), 400, 502, "body_limit"),
    (b"HTTP/1.1 400 Fixture\r\nTransfer-Encoding: chunked\r\n\r\n100\r\n" + UPSTREAM_BODY,
     400, 503, "body_read_error"),
    (fixed_response(302, UPSTREAM_BODY), 302, 502, "redirect"),
    (fixed_response(400, UPSTREAM_BODY), 400, 400, None),
    (None, None, 503, "transport_error"),
])
def test_raw_http_is_observed_without_changing_normalization(
        monkeypatch, response_bytes, raw, status, normalization):
    set_upstream(monkeypatch, response_bytes)
    trace = ReplayHTTP()
    assert gateway.forward(ROUTE, TENANT, BODY, diagnostic=trace) == (status, b"")
    assert (trace.raw_status, trace.normalization) == (raw, normalization)
    # The ordinary producer still receives its original normalized response.
    assert gateway.forward(ROUTE, TENANT, BODY) == (status, b"")


@pytest.mark.parametrize("status,expected_raw", [(400, 400), (200, 200)])
def test_oversized_response_replay_logs_raw_status_and_keeps_receipt_pending(
        tmp_path, monkeypatch, caplog, status, expected_raw):
    set_upstream(monkeypatch, fixed_response(status, UPSTREAM_BODY * 4_000))
    path = tmp_path / "replay.sqlite"
    with Journal(path, keep_open=True) as journal:
        identity = journal.append(TENANT, ROUTE, BODY)
        with journal.connection() as db:
            db.execute("UPDATE receipts SET attempts=435, due_at=0, accepted_at=1 WHERE id=?", (identity,))
        stop = Event()

        def forward(*args, **kwargs):
            result = gateway.forward(*args, **kwargs)
            stop.set()
            return result

        with caplog.at_level(logging.INFO, logger=REPLAY_LOG.name):
            journal.run(ROUTE, forward, stop, diagnostics=True)
        assert len(caplog.records) == 1
        assert f"route={ROUTE} stage=commit outcome=retry" in caplog.text
        assert "attempt_bucket=backoff_capped" in caplog.text
        assert f"raw_http={expected_raw} normalized_http=502 normalization=body_limit" in caplog.text
        assert "sqlite_error_code=None" in caplog.text
        assert_private_values_absent(caplog.text, identity)
        assert journal.pending_age(TENANT, (ROUTE,)) > 120
        with journal.connection() as db:
            assert db.execute("SELECT attempts, delivered_at, rejected_at, body FROM receipts").fetchone() == (
                436, None, None, BODY,
            )
            assert db.execute("PRAGMA synchronous").fetchone() == (2,)
            assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_native_sqlite_error_preserves_pending_receipt_and_reports_only_code(tmp_path, caplog):
    with Journal(tmp_path / "replay.sqlite", keep_open=True) as journal:
        identity = journal.append(TENANT, ROUTE, BODY)
        with journal.connection() as db:
            db.execute("""CREATE TRIGGER poisoned_fixture BEFORE UPDATE OF delivered_at ON receipts
                           BEGIN SELECT raise(ABORT, 'fixture-private-sql'); END""")
        stop = Event()

        def forward(route, tenant, body, *, diagnostic):
            assert (route, tenant, body) == (ROUTE, TENANT, BODY)
            diagnostic.raw_status = 204
            stop.set()
            return 204, b""

        with caplog.at_level(logging.INFO, logger=REPLAY_LOG.name):
            journal.run(ROUTE, forward, stop, diagnostics=True)
        assert len(caplog.records) == 1
        assert "stage=commit outcome=sqlite_error" in caplog.text
        assert "raw_http=204 normalized_http=204" in caplog.text
        assert f"sqlite_error_code={sqlite3.SQLITE_CONSTRAINT_TRIGGER}" in caplog.text
        assert_private_values_absent(caplog.text, identity)
        with journal.connection() as db:
            assert db.execute("SELECT attempts, delivered_at, rejected_at, body FROM receipts").fetchone() == (
                0, None, None, BODY,
            )


def test_diagnostics_bound_issue_and_progress_independently(tmp_path, caplog):
    with Journal(tmp_path / "replay.sqlite", keep_open=True) as journal:
        for index in range(12):
            journal.append(TENANT, ROUTE, BODY + bytes([index]))
        calls = 0
        stop = Event()

        def forward(_route, _tenant, _body, *, diagnostic):
            nonlocal calls
            calls += 1
            if calls == 12:
                stop.set()
            status = 200 if calls % 2 else 429
            diagnostic.raw_status = status
            return status, b""

        with caplog.at_level(logging.INFO, logger=REPLAY_LOG.name):
            journal.run(ROUTE, forward, stop, diagnostics=True)
        assert calls == 12
        assert len(caplog.records) == 2
        assert "outcome=delivered" in caplog.text and "outcome=retry" in caplog.text
        assert "raw_http=429 normalized_http=429" in caplog.text
        assert_private_values_absent(caplog.text)
