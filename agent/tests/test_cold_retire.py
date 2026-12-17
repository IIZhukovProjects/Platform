"""Interrupted exact-ID retirement preserves all data, images and replacements."""

import json
from types import SimpleNamespace

import pytest

from agent.src.tasks.data.cold_retire import perform

IDENTITY = "a" * 64
OTHER = "c" * 64
IMAGE = "sha256:" + "b" * 64


@pytest.fixture
def runtime(tmp_path):
    root = tmp_path / "instance"
    (root / "data").mkdir(parents=True)
    (root / "data/persistent").write_bytes(b"database")
    (root / "archive").write_bytes(b"recovery")
    state = {
        IDENTITY: {
            "Id": IDENTITY,
            "Image": IMAGE,
            "Config": {"Labels": {"platform.data.instance": root.name}},
            "State": {"Running": False, "Restarting": False, "Status": "exited"},
        }
    }
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[1] == "ps":
            return " ".join(state).encode()
        if argv[1] == "inspect":
            return json.dumps([state[identity] for identity in argv[2:]]).encode()
        if argv[1] == "rm":
            assert (root / "cold-retire.json").exists()
            assert len(argv) == 3
            del state[argv[2]]
            return b""
        raise AssertionError(argv)

    return SimpleNamespace(run=run), root, state, calls


def test_retire_and_replay_preserve_volumes_images_and_archives(runtime):
    agent, root, state, calls = runtime
    payload = {"containers": [{"id": IDENTITY, "image": IMAGE}]}
    assert perform(agent, root, "cold-volume-retire", payload)["retired"]
    assert perform(agent, root, "cold-volume-retire", payload)["retired"]
    assert (root / "data/persistent").read_bytes() == b"database"
    assert (root / "archive").read_bytes() == b"recovery"
    assert len([cmd for cmd in calls if cmd[1] == "rm"]) == 1
    assert not any("--force" in cmd or "-v" in cmd or "image" in cmd for cmd in calls)


def test_crash_after_remove_before_checkpoint_reconciles_matching_intent(runtime):
    agent, root, state, calls = runtime
    original = agent.run

    def crash(argv):
        result = original(argv)
        if argv[1] == "rm":
            raise RuntimeError("crash after removal")
        return result

    agent.run = crash
    payload = {"containers": [{"id": IDENTITY, "image": IMAGE}]}
    with pytest.raises(RuntimeError):
        perform(agent, root, "cold-volume-retire", payload)
    agent.run = original
    assert perform(agent, root, "cold-volume-retire", payload)["retired"]
    assert (root / "data/persistent").is_file()


@pytest.mark.parametrize(
    "change", ["replacement", "running", "image", "label", "missing"]
)
def test_foreign_or_unproven_source_never_removed(runtime, change):
    agent, root, state, calls = runtime
    if change == "replacement":
        state[OTHER] = state.pop(IDENTITY)
        state[OTHER]["Id"] = OTHER
    elif change == "running":
        state[IDENTITY]["State"]["Running"] = True
    elif change == "image":
        state[IDENTITY]["Image"] = "sha256:" + "d" * 64
    elif change == "label":
        state[IDENTITY]["Config"]["Labels"]["platform.data.instance"] = "other"
    else:
        state.clear()
    with pytest.raises(ValueError):
        perform(
            agent,
            root,
            "cold-volume-retire",
            {"containers": [{"id": IDENTITY, "image": IMAGE}]},
        )
    assert not any(cmd[1] == "rm" for cmd in calls)
    assert (root / "data/persistent").read_bytes() == b"database"
