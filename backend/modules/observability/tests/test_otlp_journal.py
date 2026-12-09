import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread

import pytest
from platform_backend.modules.observability.otlp_journal import Journal


@pytest.mark.parametrize("acknowledgment", [b"", b"\x0a\x00"])
def test_reopen_deduplicate_and_replay_tenant_receipts(tmp_path, acknowledgment):
    path = tmp_path / "journal.sqlite"
    first = Journal(path)
    first.append("tenant1", "/v1/logs", b"event")
    first.append("tenant1", "/v1/logs", b"event")
    first.append("tenant2", "/v1/logs", b"event")
    reopened = Journal(path)
    calls = []
    stop = Event()

    def forward(route, tenant, body):
        calls.append((route, tenant, body))
        if len(calls) == 2:
            stop.set()
        return (200, acknowledgment) if tenant == "tenant1" else (200, b"\x0a\x02\x08\x01")

    reopened.run("/v1/logs", forward, stop)
    assert calls == [
        ("/v1/logs", "tenant1", b"event"),
        ("/v1/logs", "tenant2", b"event"),
    ]
    with reopened.connection() as db:
        delivered = db.execute(
            "SELECT tenant, delivered_at IS NOT NULL, rejected_at IS NOT NULL FROM receipts ORDER BY tenant"
        ).fetchall()
    assert delivered == [("tenant1", 1, 0), ("tenant2", 0, 1)]


def test_live_signals_and_backfill_share_replay(tmp_path):
    journal = Journal(tmp_path / "journal.sqlite")
    journal.append("tenant", "/v1/traces", b"trace")
    journal.append("tenant", "/v1/logs", b"backfill")
    with journal.connection() as db:
        db.execute("UPDATE receipts SET due_at=0 WHERE route='/v1/logs'")
    for sequence in range(6):
        journal.append("tenant", "/v1/logs", bytes([sequence]))
    calls = []
    stop = Event()

    def forward(route, _tenant, body):
        assert route == "/v1/logs"
        calls.append(body)
        if len(calls) == 7:
            stop.set()
        return 200, b""

    journal.run("/v1/logs", forward, stop)
    assert calls == [b"\x00", b"\x01", b"\x02", b"\x03", b"backfill", b"\x04", b"\x05"]
    with journal.connection() as db:
        assert db.execute("SELECT body FROM receipts WHERE delivered_at IS NULL").fetchall() == [
            (b"trace",),
        ]


def test_full_journal_preserves_unexported_receipts(tmp_path):
    journal = Journal(tmp_path / "journal.sqlite", size_limit=128 * 1024)
    first = b"a" * 32_768
    journal.append("tenant", "/v1/logs", first)
    with pytest.raises(sqlite3.OperationalError, match="full"):
        journal.append("tenant", "/v1/logs", b"b" * 131_072)
    with journal.connection() as db:
        assert db.execute("SELECT body FROM receipts").fetchall() == [(first,)]


def test_pruning_removes_only_expired_completed_receipts(tmp_path):
    journal = Journal(tmp_path / "journal.sqlite")
    with journal.connection() as db:
        db.executemany(
            """INSERT INTO receipts(id, tenant, route, body, due_at, delivered_at, rejected_at)
               VALUES (?, 'tenant', '/v1/logs', X'00', 0, ?, ?)""",
            [
                ("delivered", 10, None),
                ("rejected", None, 10),
                ("recent", 60, None),
                ("pending", None, None),
            ],
        )
    journal.prune(50)
    with journal.connection() as db:
        assert db.execute("SELECT id FROM receipts ORDER BY id").fetchall() == [
            ("pending",),
            ("recent",),
        ]


def test_concurrent_acknowledgments_are_committed_by_the_writer(tmp_path):
    journal = Journal(tmp_path / "journal.sqlite")
    stop = Event()
    worker = Thread(target=journal.run_writer, args=(stop,))
    worker.start()
    try:
        assert journal.writer_ready.wait(2)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda body: journal.append("tenant", "/v1/metrics", body), [b"same", b"different"] * 12))
        with journal.connection() as db:
            assert db.execute("SELECT body FROM receipts ORDER BY body").fetchall() == [(b"different",), (b"same",)]
    finally:
        stop.set()
        worker.join(timeout=2)
    assert not worker.is_alive()


def test_online_backup_replays_only_committed_receipts(tmp_path):
    from agent.src.tasks.observability_journal import restore_journal, snapshot_journal

    primary, recovery = (tmp_path / name for name in ("primary", "recovery"))
    for root in (primary, recovery):
        (root / "volume-otlp-journal").mkdir(parents=True)
    first = Journal(primary / "volume-otlp-journal" / "receipts.sqlite")
    second = Journal(recovery / "volume-otlp-journal" / "receipts.sqlite")
    first.append("tenant", "/v1/logs", b"before snapshot")
    archive = tmp_path / "snapshot.tar.gz"
    with first.connection() as writer:
        writer.execute("UPDATE receipts SET body=?", (b"uncommitted",))
        snapshot_journal(primary, archive)
    assert restore_journal(recovery, archive) == {"receiptsAdded": 1}
    assert restore_journal(recovery, archive) == {"receiptsAdded": 0}
    with second.connection() as db:
        assert db.execute("SELECT body, delivered_at FROM receipts").fetchall() == [
            (b"before snapshot", None)
        ]


def test_pressure_cleanup_preserves_pending_and_recent_receipts(tmp_path, monkeypatch):
    import time
    from platform_backend.modules.observability.otlp_journal import PRESSURE_RETENTION

    journal = Journal(tmp_path / "journal.sqlite", size_limit=256 * 1024)
    now = time.time()
    with journal.connection() as db:
        db.executemany(
            "INSERT INTO receipts(id,tenant,route,body,due_at,delivered_at) VALUES (?, 'p', '/v1/logs', ?, 0, ?)",
            [("old", b"x" * 140000, now - PRESSURE_RETENTION - 1),
             ("recent", b"y" * 32000, now), ("pending", b"z" * 32000, None)],
        )
    stop = Event()
    # One maintenance tick, without waiting a real second.
    monkeypatch.setattr(stop, "wait", lambda _: stop.set())
    journal.maintenance(stop)
    with journal.connection() as db:
        assert db.execute("SELECT id FROM receipts ORDER BY id").fetchall() == [("pending",), ("recent",)]
