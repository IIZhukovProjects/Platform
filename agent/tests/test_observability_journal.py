"""Real SQLite snapshots preserve peer-copy obligations during HA recovery."""
from pathlib import Path
import sqlite3
import pytest
from agent.src.tasks.observability_journal import snapshot_journal, restore_journal


def journal(root, *, ha):
    directory = root / "volume-otlp-journal"
    directory.mkdir(parents=True)
    path = directory / "receipts.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE receipts(id TEXT PRIMARY KEY, tenant TEXT NOT NULL, route TEXT NOT NULL, body BLOB NOT NULL, due_at REAL NOT NULL, delivered_at REAL)")
        if ha:
            for name, kind in (("accepted_at", "REAL"), ("replica_due_at", "REAL"), ("replicated_at", "REAL"), ("replica_attempts", "INTEGER DEFAULT 0")):
                db.execute("ALTER TABLE receipts ADD COLUMN " + name + " " + kind)
    return path


def row(path, ident="one", **state):
    values = dict(id=ident, tenant="tenant", route="/v1/traces", body=b"payload", due_at=1, **state)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO receipts(" + ",".join(values) + ") VALUES(" + ",".join("?" for _ in values) + ")", tuple(values.values()))


def read(path):
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        return [dict(v) for v in db.execute("SELECT * FROM receipts ORDER BY id")]


def archive(tmp_path, source):
    path = tmp_path / "snapshot.tgz"
    snapshot_journal(source, path)
    return path


def test_ha_restore_retains_pending_peer_copy_and_retry_metadata(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    saved, live = journal(source, ha=True), journal(target, ha=True)
    row(saved, accepted_at=10, replica_due_at=20, replicated_at=None, replica_attempts=7, delivered_at=12)
    assert restore_journal(target, archive(tmp_path, source)) == {"receiptsAdded": 1}
    result, = read(live)
    assert (result["accepted_at"], result["replica_due_at"], result["replicated_at"], result["replica_attempts"]) == (10, 20, None, 7)
    assert result["body"] == b"payload" and result["delivered_at"] is None


@pytest.mark.parametrize("peer_ack", [None, 99])
def test_merge_keeps_live_delivery_and_never_undoes_newer_peer_ack(tmp_path, peer_ack):
    source, target = tmp_path / "source", tmp_path / "target"
    saved, live = journal(source, ha=True), journal(target, ha=True)
    row(saved, accepted_at=10, replica_due_at=20, replicated_at=None, replica_attempts=2)
    row(live, delivered_at=77, replicated_at=peer_ack)
    assert restore_journal(target, archive(tmp_path, source)) == {"receiptsAdded": 0}
    result, = read(live)
    assert result["delivered_at"] == 77 and result["replicated_at"] == peer_ack
    assert result["replica_due_at"] == (20 if peer_ack is None else None)


def test_ha_restore_into_old_journal_fails_without_losing_obligations(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    saved, live = journal(source, ha=True), journal(target, ha=False)
    row(saved, replica_due_at=20)
    row(live, ident="existing")
    before = read(live)
    with pytest.raises(ValueError, match="Upgrade"):
        restore_journal(target, archive(tmp_path, source))
    assert read(live) == before


def test_old_snapshot_still_restores_into_ha_journal(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    saved, live = journal(source, ha=False), journal(target, ha=True)
    row(saved)
    assert restore_journal(target, archive(tmp_path, source)) == {"receiptsAdded": 1}
    result = read(live)[0]
    assert result["replica_due_at"] is None
    assert result["accepted_at"] > 0
    accepted_at = result["accepted_at"]
    restore_journal(target, archive(tmp_path, source))
    assert read(live)[0]["accepted_at"] == accepted_at


def test_conflicting_body_cannot_partially_merge_other_receipts(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    saved, live = journal(source, ha=True), journal(target, ha=True)
    row(saved, replica_due_at=20)
    row(saved, ident="new", replica_due_at=30)
    row(live)
    with sqlite3.connect(live) as db: db.execute("UPDATE receipts SET body=?", (b"different",))
    before = read(live)
    with pytest.raises(ValueError, match="identity"):
        restore_journal(target, archive(tmp_path, source))
    assert read(live) == before


def test_known_older_acceptance_is_not_reset_when_merging_pending_local_row(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    saved, live = journal(source, ha=True), journal(target, ha=True)
    row(saved, accepted_at=10, replica_due_at=20)
    row(live)
    restore_journal(target, archive(tmp_path, source))
    assert read(live)[0]["accepted_at"] == 10
