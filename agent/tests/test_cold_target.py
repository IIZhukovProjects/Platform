"""Read-only destination admission never creates state or touches occupied data."""

from types import SimpleNamespace

import pytest

from agent.src.tasks.data.cold_target import inspect_target


def test_absent_identity_is_available_without_creating_any_files(tmp_path):
    runtime = SimpleNamespace(root=tmp_path, run=lambda _: b"")
    assert inspect_target(runtime, "new-instance") == {"available": True}
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "entry", ["data", "compose.json", "cold-import.json", ".cold-import", "unknown"]
)
def test_retained_data_and_unfinished_imports_block_without_mutation(tmp_path, entry):
    root = tmp_path / "instances" / "instance"
    root.mkdir(parents=True)
    (root / entry).write_bytes(b"retained")
    runtime = SimpleNamespace(root=tmp_path, run=lambda _: b"")
    assert not inspect_target(runtime, "instance")["available"]
    assert (root / entry).read_bytes() == b"retained"


@pytest.mark.parametrize("match", ["label", "name"])
def test_stopped_or_orphan_same_identity_containers_block(tmp_path, match):
    def run(argv):
        return b"a" * 64 if argv[-1].startswith(match + "=") else b""

    assert not inspect_target(SimpleNamespace(root=tmp_path, run=run), "instance")[
        "available"
    ]
    assert list(tmp_path.iterdir()) == []


def test_empty_task_control_files_are_allowed_but_symlinks_refused(tmp_path):
    root = tmp_path / "instances" / "instance"
    root.mkdir(parents=True)
    (root / "lock").touch()
    (root / "fence").write_text("5")
    runtime = SimpleNamespace(root=tmp_path, run=lambda _: b"")
    assert inspect_target(runtime, "instance")["available"]
    (root / "fence").unlink()
    (root / "fence").symlink_to(tmp_path / "foreign")
    assert not inspect_target(runtime, "instance")["available"]
