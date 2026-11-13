import sqlite3
from threading import Event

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

    reopened.run(forward, stop)
    assert calls == [
        ("/v1/logs", "tenant1", b"event"),
        ("/v1/logs", "tenant2", b"event"),
    ]
    with reopened.connection() as db:
        delivered = db.execute(
            "SELECT tenant, delivered_at IS NOT NULL, attempts FROM receipts ORDER BY tenant"
        ).fetchall()
    assert delivered == [("tenant1", 1, 0), ("tenant2", 0, 1)]


def test_full_journal_preserves_unexported_receipts(tmp_path):
    journal = Journal(tmp_path / "journal.sqlite", size_limit=128 * 1024)
    first = b"a" * 32_768
    journal.append("tenant", "/v1/logs", first)
    with pytest.raises(sqlite3.OperationalError, match="full"):
        journal.append("tenant", "/v1/logs", b"b" * 131_072)
    with journal.connection() as db:
        assert db.execute("SELECT body FROM receipts").fetchall() == [(first,)]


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
