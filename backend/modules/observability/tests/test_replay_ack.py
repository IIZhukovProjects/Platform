"""Replay keeps an upstream response while its durable local write is outstanding."""

from contextlib import contextmanager
from http.client import HTTPConnection
import logging
import sqlite3
import time
from threading import Event, Thread

import pytest

from platform_backend.modules.observability.otlp_gateway import GatewayServer
from platform_backend.modules.observability.otlp_journal import Journal, REPLAY_LOG, Write


TENANT = "fixture"
ROUTE = "/v1/traces"
BODY = bytes.fromhex("0a050a0300ff10")


def receipt(journal, identity):
    with journal.connection() as db:
        return db.execute(
            "SELECT body, delivered_at, rejected_at, attempts, accepted_at, due_at FROM receipts WHERE id=?",
            (identity,),
        ).fetchone()


@contextmanager
def worker(stop, target, *args, **kwargs):
    thread = Thread(target=target, args=(*args, stop), kwargs=kwargs, daemon=True)
    thread.start()
    try:
        yield thread
    finally:
        stop.set()
        thread.join(3)
        assert not thread.is_alive()


def wait_for(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_replay_waits_through_full_queue_and_late_durable_commit(tmp_path, monkeypatch):
    stop = Event()
    writer_blocked, unblock_writer = Event(), Event()
    ack_blocked, unblock_ack = Event(), Event()
    upstream_finished = Event()
    calls = []
    with Journal(tmp_path / "replay.sqlite") as journal:
        identity = journal.append(TENANT, ROUTE, BODY)
        original = receipt(journal, identity)
        execute = journal._execute_write

        def delayed_write(db, item):
            if item.statement == "SELECT 1":
                writer_blocked.set()
                assert unblock_writer.wait(6)
            if item.statement.startswith("UPDATE receipts SET delivered_at"):
                ack_blocked.set()
                assert unblock_ack.wait(7)
            return execute(db, item)

        def accept(route, tenant, body):
            calls.append((route, tenant, body))
            upstream_finished.set()
            return 200, b""

        monkeypatch.setattr(journal, "_execute_write", delayed_write)
        with worker(stop, journal.run_writer):
            try:
                assert journal.writer_ready.wait(2)
                journal.writes.put_nowait(Write("SELECT 1", ()))
                assert writer_blocked.wait(2)
                for _ in range(journal.writes.maxsize):
                    journal.writes.put_nowait(Write("SELECT 2", ()))
                with worker(stop, journal.run, ROUTE, accept):
                    assert upstream_finished.wait(2)
                    with pytest.raises(sqlite3.OperationalError, match="Receipt writer queue full"):
                        journal.append(TENANT, ROUTE, b"another producer")
                    assert not ack_blocked.wait(0.2)
                    unblock_writer.set()
                    assert ack_blocked.wait(2)
                    # Exceed the ordinary producer's four-second response limit.
                    assert not stop.wait(4.2)
                    assert calls == [(ROUTE, TENANT, BODY)]
                    assert receipt(journal, identity) == original
                    unblock_ack.set()
                    wait_for(lambda: receipt(journal, identity)[1] is not None)
                    assert calls == [(ROUTE, TENANT, BODY)]
                    current = receipt(journal, identity)
                    assert current[0] == BODY and current[2:] == original[2:]
                    with journal.connection() as db:
                        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
                        assert db.execute("PRAGMA synchronous").fetchone() == (2,)
            finally:
                unblock_writer.set()
                unblock_ack.set()


@pytest.mark.parametrize("status,payload,terminal", [
    (200, b"\x0a\x00", "delivered"),
    (200, b"\x0a\x02\x08\x01", "rejected"),
    (400, b"", "rejected"),
    (503, b"", "retry"),
])
def test_local_sqlite_failure_retries_transition_without_post(
        tmp_path, monkeypatch, caplog, status, payload, terminal):
    stop = Event()
    with Journal(tmp_path / "replay.sqlite") as journal:
        identity = journal.append(TENANT, ROUTE, BODY)
        with journal.connection() as db:
            db.execute("UPDATE receipts SET due_at=0, attempts=5 WHERE id=?", (identity,))
        original = receipt(journal, identity)
        execute = journal._execute_write
        writes = []
        calls = []

        def fail_first_write(db, item):
            writes.append((item.statement, item.params))
            if len(writes) == 1:
                db.execute("SELECT synthetic_nonexistent_sqlite_function()")
            return execute(db, item)

        def forward(route, tenant, body, *, diagnostic):
            calls.append((route, tenant, body))
            diagnostic.raw_status = status
            return status, payload

        monkeypatch.setattr(journal, "_execute_write", fail_first_write)
        with worker(stop, journal.run_writer):
            assert journal.writer_ready.wait(2)
            with caplog.at_level(logging.INFO, logger=REPLAY_LOG.name):
                with worker(stop, journal.run, ROUTE, forward, diagnostics=True):
                    wait_for(lambda: receipt(journal, identity) != original)
        assert calls == [(ROUTE, TENANT, BODY)]
        assert len(writes) == 2 and writes[0] == writes[1]
        assert f"sqlite_error_code={sqlite3.SQLITE_ERROR}" in caplog.text
        body, delivered, rejected, attempts, accepted, due = receipt(journal, identity)
        assert (body, accepted) == (BODY, original[4])
        assert (delivered is not None) == (terminal == "delivered")
        assert (rejected is not None) == (terminal == "rejected")
        assert attempts == (6 if terminal == "retry" else 5)
        assert (due > original[5]) == (terminal == "retry")


@pytest.mark.parametrize("writer_exits_first", [False, True])
def test_shutdown_or_writer_exit_keeps_receipt_pending(tmp_path, monkeypatch, writer_exits_first):
    writer_stop, replay_stop = Event(), Event()
    writer_blocked, release_writer = Event(), Event()
    post_seen, release_response = Event(), Event()
    calls = []
    with Journal(tmp_path / "replay.sqlite") as journal:
        identity = journal.append(TENANT, ROUTE, BODY)
        original = receipt(journal, identity)
        execute = journal._execute_write

        def block_writer(db, item):
            if item.statement == "SELECT 1":
                writer_blocked.set()
                assert release_writer.wait(6)
            return execute(db, item)

        def post(route, tenant, body):
            calls.append((route, tenant, body))
            post_seen.set()
            if writer_exits_first:
                assert release_response.wait(3)
            return 200, b""

        monkeypatch.setattr(journal, "_execute_write", block_writer)
        with worker(writer_stop, journal.run_writer) as writer:
            try:
                assert journal.writer_ready.wait(2)
                if not writer_exits_first:
                    journal.writes.put_nowait(Write("SELECT 1", ()))
                    assert writer_blocked.wait(2)
                with worker(replay_stop, journal.run, ROUTE, post) as replay:
                    assert post_seen.wait(2)
                    if writer_exits_first:
                        writer_stop.set()
                        writer.join(2)
                        assert not writer.is_alive() and not journal.writer_ready.is_set()
                        release_response.set()
                    else:
                        wait_for(lambda: journal.writes.qsize() == 1)
                        writer_stop.set()
                        replay_stop.set()
                    replay.join(2)
                    assert not replay.is_alive()
                    assert calls == [(ROUTE, TENANT, BODY)]
            finally:
                release_response.set()
                release_writer.set()
        assert receipt(journal, identity) == original


def test_retry_after_commit_error_keeps_original_delivery_stamp(tmp_path, monkeypatch, caplog):
    stop = Event()
    writes = []
    calls = []
    with Journal(tmp_path / "replay.sqlite") as journal:
        identity = journal.append(TENANT, ROUTE, BODY)
        execute = journal._execute_write

        def lose_completion(db, item):
            writes.append(item.params)
            execute(db, item)
            if len(writes) == 1:
                # Simulate the caller observing an error despite a durable commit.
                db.commit()
                db.execute("SELECT synthetic_nonexistent_sqlite_function()")

        def forward(route, tenant, body, *, diagnostic):
            calls.append((route, tenant, body))
            diagnostic.raw_status = 200
            return 200, b""

        monkeypatch.setattr(journal, "_execute_write", lose_completion)
        with worker(stop, journal.run_writer):
            assert journal.writer_ready.wait(2)
            with caplog.at_level(logging.INFO, logger=REPLAY_LOG.name):
                with worker(stop, journal.run, ROUTE, forward, diagnostics=True):
                    wait_for(lambda: "outcome=delivered" in caplog.text)
        assert calls == [(ROUTE, TENANT, BODY)]
        assert len(writes) == 2 and writes[0] == writes[1]
        assert writes[0] == (receipt(journal, identity)[1], identity)


def test_fatal_writer_cannot_acknowledge_uncommitted_receipt(tmp_path, monkeypatch):
    class WriterFailure(Exception):
        pass

    writer_stop, replay_stop = Event(), Event()
    failed = Event()
    writes = []
    with Journal(tmp_path / "replay.sqlite") as journal:
        identity = journal.append(TENANT, ROUTE, BODY)
        original = receipt(journal, identity)
        calls = []

        def terminate_writer(db, item):
            writes.append(item)
            db.execute(item.statement, item.params)
            raise WriterFailure()

        def writer(stop):
            try:
                journal.run_writer(stop)
            except WriterFailure:
                failed.set()

        def forward(route, tenant, body):
            calls.append((route, tenant, body))
            return 200, b""

        monkeypatch.setattr(journal, "_execute_write", terminate_writer)
        with GatewayServer(("127.0.0.1", 0), bytes(32), journal=journal) as server:
            listener = Thread(target=server.serve_forever, daemon=True)
            listener.start()

            def readiness():
                http = HTTPConnection(*server.server_address, timeout=2)
                try:
                    http.request("GET", "/readyz")
                    return http.getresponse().status
                finally:
                    http.close()

            try:
                with worker(writer_stop, writer):
                    assert journal.writer_ready.wait(2)
                    assert readiness() == 204
                    with worker(replay_stop, journal.run, ROUTE, forward) as replay:
                        assert failed.wait(2)
                        replay.join(2)
                        assert not replay.is_alive()
                    assert readiness() == 503
                    with pytest.raises(sqlite3.OperationalError, match="Receipt writer unavailable"):
                        journal.append(TENANT, ROUTE, b"new producer")
            finally:
                server.shutdown()
                listener.join(2)
        assert calls == [(ROUTE, TENANT, BODY)]
        assert len(writes) == 1 and not writes[0].done.is_set()
        assert receipt(journal, identity) == original
