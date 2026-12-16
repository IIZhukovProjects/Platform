"""Real SQLite snapshots preserve peer-copy obligations during HA recovery."""

import sqlite3

import pytest

from agent.src.tasks.observability.journal import restore_journal, snapshot_journal


def journal(root, *, ha):
    directory = root / "volume-otlp-journal"
    directory.mkdir(parents=True)
    path = directory / "receipts.sqlite"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE receipts(id TEXT PRIMARY KEY, tenant TEXT NOT NULL, route TEXT NOT NULL, body BLOB NOT NULL, due_at REAL NOT NULL, delivered_at REAL)"
        )
        if ha:
            for name, kind in (
                ("accepted_at", "REAL"),
                ("replica_due_at", "REAL"),
                ("replicated_at", "REAL"),
                ("replica_attempts", "INTEGER DEFAULT 0"),
            ):
                db.execute("ALTER TABLE receipts ADD COLUMN " + name + " " + kind)
    return path


def row(path, ident="one", **state):
    values = dict(
        id=ident,
        tenant="tenant",
        route="/v1/traces",
        body=b"payload",
        due_at=1,
        **state,
    )
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO receipts("
            + ",".join(values)
            + ") VALUES("
            + ",".join("?" for _ in values)
            + ")",
            tuple(values.values()),
        )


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
    row(
        saved,
        accepted_at=10,
        replica_due_at=20,
        replicated_at=None,
        replica_attempts=7,
        delivered_at=12,
    )
    assert restore_journal(target, archive(tmp_path, source)) == {"receiptsAdded": 1}
    (result,) = read(live)
    assert (
        result["accepted_at"],
        result["replica_due_at"],
        result["replicated_at"],
        result["replica_attempts"],
    ) == (10, 20, None, 7)
    assert result["body"] == b"payload" and result["delivered_at"] is None


@pytest.mark.parametrize("peer_ack", [None, 99])
def test_merge_keeps_live_delivery_and_never_undoes_newer_peer_ack(tmp_path, peer_ack):
    source, target = tmp_path / "source", tmp_path / "target"
    saved, live = journal(source, ha=True), journal(target, ha=True)
    row(
        saved, accepted_at=10, replica_due_at=20, replicated_at=None, replica_attempts=2
    )
    row(live, delivered_at=77, replicated_at=peer_ack)
    assert restore_journal(target, archive(tmp_path, source)) == {"receiptsAdded": 0}
    (result,) = read(live)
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
    with sqlite3.connect(live) as db:
        db.execute("UPDATE receipts SET body=?", (b"different",))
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


def split(root):
    import hashlib
    import json
    from uuid import uuid4

    from agent.src.tasks.observability.journal import (
        ANCHOR,
        CATALOG,
        DIRECTORY,
        SIGNALS,
    )

    live = journal(root, ha=True)
    base = live.parent
    (base / DIRECTORY).mkdir()
    ids = {key: uuid4().hex for key in SIGNALS}
    config = {"version": 1, "identities": ids, "limits": dict.fromkeys(SIGNALS, 16)}
    raw = json.dumps(config).encode()
    (base / CATALOG).write_bytes(raw)
    (base / ANCHOR).write_text(hashlib.sha256(raw).hexdigest() + "\n")
    lanes = {}
    for key, ident in ids.items():
        path = base / DIRECTORY / (key + ".sqlite")
        path.write_bytes(live.read_bytes())
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE journal_partition (id TEXT PRIMARY KEY)")
            db.execute("INSERT INTO journal_partition VALUES (?)", (ident,))
        lanes[key] = path
    return live, lanes


def test_partitioned_snapshot_round_trip_with_different_target_identities(tmp_path):
    import fcntl

    from agent.src.tasks.observability.journal import ANCHOR, journal_files

    source, target = tmp_path / "source", tmp_path / "target"
    saved, parts = split(source)
    live, lanes = split(target)
    row(saved, ident="legacy")
    for signal, path in parts.items():
        row(path, ident=signal, replica_due_at=10)
        with sqlite3.connect(path) as db:
            db.execute("UPDATE receipts SET route=?", ("/v1/" + signal,))
    row(lanes["traces"], ident="traces", replicated_at=37)
    path = archive(tmp_path, source)
    with (live.parent / ANCHOR).open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        with pytest.raises(ValueError, match="Stop"):
            restore_journal(target, path)
        assert not read(live)
    assert restore_journal(target, path) == {"receiptsAdded": 3}
    assert restore_journal(target, path) == {"receiptsAdded": 0}
    assert len(journal_files(target)) == 4
    assert read(lanes["metrics"])[0]["replica_due_at"] == 10
    assert read(lanes["logs"])[0]["replica_due_at"] == 10
    assert read(lanes["traces"])[0]["replicated_at"] == 37
    assert read(live)[0]["id"] == "legacy"


@pytest.mark.parametrize("damage", ["anchor", "leaf", "catalog", "uuid"])
def test_split_snapshot_never_silently_exports_legacy_only(tmp_path, damage):
    from agent.src.tasks.observability.journal import ANCHOR, CATALOG

    source = tmp_path / "source"
    saved, parts = split(source)
    if damage == "uuid":
        with sqlite3.connect(parts["logs"]) as db:
            db.execute("UPDATE journal_partition SET id='other'")
    else:
        {
            "anchor": saved.parent / ANCHOR,
            "leaf": parts["logs"],
            "catalog": saved.parent / CATALOG,
        }[damage].unlink()
    with pytest.raises(ValueError):
        archive(tmp_path, source)
    assert not (tmp_path / "snapshot.tgz").exists()


@pytest.mark.parametrize(
    "collision", ["different-owner", "conflict", "wrong-route", "old-backup"]
)
def test_split_restore_validates_all_partitions_before_commit(tmp_path, collision):
    source, target = tmp_path / "source", tmp_path / "target"
    live, lanes = split(target)
    if collision == "old-backup":
        row(journal(source, ha=True))
    else:
        saved, parts = split(source)
        row(saved, ident="legacy")
        if collision == "different-owner":
            row(lanes["traces"], ident="legacy")
        if collision == "conflict":
            row(parts["traces"])
            row(lanes["traces"])
            with sqlite3.connect(lanes["traces"]) as db:
                db.execute("UPDATE receipts SET body=x'1234'")
        if collision == "wrong-route":
            row(parts["metrics"])
    with pytest.raises(ValueError):
        restore_journal(target, archive(tmp_path, source))
    assert not read(live)


def test_signal_journal_apply_refuses_rollback_before_replacing_bundle(tmp_path):
    import json

    from agent.src.tasks.observability.journal import guard_journal_apply

    split(tmp_path)
    env = {"OTLP_JOURNAL_PATH": "/journal/receipts.sqlite"}
    volumes = ["./volume-otlp-journal:/journal"]

    def check():
        guard_journal_apply(
            tmp_path,
            {
                "compose.json": json.dumps(
                    {"services": {"otlp": {"environment": env, "volumes": volumes}}}
                )
            },
        )

    with pytest.raises(ValueError):
        check()
    env["OTLP_JOURNAL_SIGNAL_LIMITS"] = '{"logs":16,"metrics":16,"traces":16}'
    check()
    volumes.append("./replacement:/journal")
    with pytest.raises(ValueError, match="bind"):
        check()
    volumes.pop()
    env["OTLP_JOURNAL_SIGNAL_LIMITS"] = '{"logs":16,"metrics":32,"traces":16}'
    with pytest.raises(ValueError):
        check()


def test_snapshot_rejects_ambiguous_generation_before_publishing(tmp_path):
    source = tmp_path / "source"
    saved, parts = split(source)
    row(saved)
    row(parts["traces"])
    with pytest.raises(ValueError, match="generations"):
        archive(tmp_path, source)
    assert not (tmp_path / "snapshot.tgz").exists()


def test_journal_status_requires_exclusive_witness_for_offline(tmp_path):
    import fcntl

    from agent.src.tasks.observability.journal import ANCHOR, journal_status

    saved, _ = split(tmp_path)
    assert journal_status(tmp_path)["offline"]
    with (saved.parent / ANCHOR).open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        assert not journal_status(tmp_path)["offline"]
        assert journal_status(tmp_path)["signalLimitsMiB"]["metrics"] == 16
        archive(tmp_path, tmp_path)


def test_status_preserves_fence_and_refuses_stale_or_absent_instance(tmp_path):
    from agent.src.settings import Settings
    from agent.src.tasks.runtime import DataRuntime

    runtime = DataRuntime(Settings.load(tmp_path, "offline-test-only-journal-status"))
    with runtime.instance("fixture", 41) as root:
        split(root)
    with runtime.instance("fixture", 999999, observe=True) as root:
        assert runtime.perform(root, "journal-status", {})["offline"]
    assert (root / "fence").read_text() == "41"
    with pytest.raises(ValueError, match="Stale"):
        with runtime.instance("fixture", 40, observe=True):
            pass
    with pytest.raises(FileNotFoundError):
        with runtime.instance("absent", 999999, observe=True):
            pass
    assert not (root.parent / "absent").exists()


def test_partition_activation_requires_free_space_before_replacement(
    tmp_path, monkeypatch
):
    import json
    from types import SimpleNamespace

    from agent.src.tasks.observability.journal import guard_journal_apply

    service = {
        "volumes": ["./volume-otlp-journal:/journal"],
        "environment": {
            "OTLP_JOURNAL_SIGNAL_LIMITS": '{"logs":16,"metrics":16,"traces":16}',
            "OTLP_JOURNAL_PATH": "/journal/receipts.sqlite",
        },
    }
    payload = {"compose.json": json.dumps({"services": {"otlp": service}})}
    fs = SimpleNamespace(f_bavail=967, f_frsize=1024**2)
    monkeypatch.setattr("os.statvfs", lambda _: fs)
    with pytest.raises(ValueError, match="Insufficient"):
        guard_journal_apply(tmp_path, payload)
    fs.f_bavail += 1
    guard_journal_apply(tmp_path, payload)


def test_status_never_opens_sqlite_or_creates_wal_sidecars(tmp_path, monkeypatch):
    from agent.src.tasks.observability.journal import journal_status

    split(tmp_path)
    before = set(tmp_path.rglob("*"))
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **kw: pytest.fail("status opened SQLite")
    )
    assert journal_status(tmp_path)["offline"]
    assert before == set(tmp_path.rglob("*"))
