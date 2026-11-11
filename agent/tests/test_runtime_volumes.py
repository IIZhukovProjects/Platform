"""Bundle permissions are explicit and remain inside declared volume directories."""

import stat

import pytest

from agent.src.settings import Settings
from agent.src.tasks.data_runtime import DataRuntime


def test_only_explicit_volume_gets_group_write_and_changes_invalidate_bundle(
    tmp_path, monkeypatch
):
    runtime = DataRuntime(
        Settings.load(tmp_path, "test-agent-token-that-is-long-enough")
    )
    monkeypatch.setattr("agent.src.tasks.data_runtime.os.chown", lambda *_: None)
    calls = []
    monkeypatch.setattr(
        runtime, "compose", lambda root, *args: calls.append(args) or b"[]"
    )
    root = runtime.root / "fixture"
    root.mkdir()
    payload = {
        "files": {"compose.json": "{}", "secret": "fixture"},
        "directories": ["volume-queue", "volume-data"],
    }
    try:
        runtime.perform(root, "apply", payload)
        original = (root / "bundle.hash").read_text()
        runtime.perform(
            root, "apply", {**payload, "groupWritableDirectories": ["volume-queue"]}
        )
        assert (root / "bundle.hash").read_text() != original
        for name, mode in (
            ("volume-queue", 0o770),
            ("volume-data", 0o700),
            ("secret", 0o600),
        ):
            assert stat.S_IMODE((root / name).stat().st_mode) == mode
        runtime.perform(root, "apply", payload)
        assert (root / "bundle.hash").read_text() == original
        assert stat.S_IMODE((root / "volume-queue").stat().st_mode) == 0o700
        for invalid in (
            ["../escape"],
            ["data"],
            ["undeclared"],
            [None],
            "volume-queue",
        ):
            before = len(calls)
            with pytest.raises(ValueError, match="group-writable"):
                runtime.perform(
                    root, "apply", {**payload, "groupWritableDirectories": invalid}
                )
            assert len(calls) == before
    finally:
        runtime.close()
