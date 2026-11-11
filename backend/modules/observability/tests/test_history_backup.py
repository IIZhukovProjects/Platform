import json

import pytest
from platform_backend.modules.observability.otlp_journal import Journal
from platform_vps_worker.observability_bundle import render_bundle

from agent.src.tasks import observability_history as history


def prepare(root, content):
    root.mkdir()
    for name, value in render_bundle(
        "10.77.0.2", 19001, "fixture", 30001, "00" * 32
    ).items():
        (root / name).write_text(value)
    for service in history.SERVICES:
        directory = root / f"volume-{service}"
        directory.mkdir()
        (directory / "block").write_text(content)
    volume = root / "volume-otlp-journal"
    volume.mkdir()
    return Journal(volume / "receipts.sqlite")


def test_history_restore_keeps_old_volumes_and_replays_recent_packets(
    tmp_path, monkeypatch
):
    source, target = tmp_path / "source", tmp_path / "target"
    prepare(source, "archive")
    journal = prepare(target, "original")
    for item in (b"older", b"newer"):
        journal.append("tenant", "/v1/logs", item)
    with journal.connection() as db:
        db.execute("UPDATE receipts SET delivered_at=10 WHERE body=?", (b"older",))
        db.execute("UPDATE receipts SET delivered_at=20 WHERE body=?", (b"newer",))
    archive = tmp_path / "archive.tar.gz"
    calls = []
    monkeypatch.setattr(history.os, "chown", lambda *_: None)

    def compose(root, *args):
        calls.append((root, args))

    history.snapshot_history(source, archive, compose)
    assert calls[0][1][0] == "stop"
    assert "otlp" not in calls[0][1]
    assert "readiness" in calls[0][1]
    assert calls[1][1] == (
        "up", "--detach", "--no-recreate", "--wait", "--wait-timeout", "180"
    )
    result = history.restore_history(target, archive, "fixture", 15, compose)
    assert "otlp" in calls[2][1]
    assert "readiness" in calls[2][1]
    for service in history.SERVICES:
        volume = f"volume-{service}"
        assert (target / volume / "block").read_text() == "archive"
        assert (
            target / result["previousVolumes"] / volume / "block"
        ).read_text() == "original"
    with journal.connection() as db:
        assert dict(db.execute("SELECT body, delivered_at FROM receipts")) == {
            b"older": 10.0,
            b"newer": None,
        }


def test_history_restore_rejects_wrong_version_and_rolls_back_start_failure(
    tmp_path, monkeypatch
):
    source, target = tmp_path / "source", tmp_path / "target"
    prepare(source, "archive")
    prepare(target, "original")
    archive = tmp_path / "archive.tar.gz"
    history.snapshot_history(source, archive, lambda *_: None)
    monkeypatch.setattr(history.os, "chown", lambda *_: None)
    original = (target / "tempo.json").read_text()
    (target / "tempo.json").write_text(json.dumps({"changed": True}))
    with pytest.raises(ValueError, match="versions or config"):
        history.restore_history(
            target, archive, "mismatch", 0, lambda *_: pytest.fail("stopped live stack")
        )
    (target / "tempo.json").write_text(original)
    starts = []

    def compose(_root, command, *_):
        if command == "up":
            starts.append(command)
            if len(starts) == 1:
                raise RuntimeError("start failed")

    with pytest.raises(RuntimeError, match="start failed"):
        history.restore_history(target, archive, "rollback", 0, compose)
    assert len(starts) == 2
    for service in history.SERVICES:
        assert (target / f"volume-{service}" / "block").read_text() == "original"
