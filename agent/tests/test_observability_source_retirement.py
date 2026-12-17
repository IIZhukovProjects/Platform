"""Legacy compose-only source retirement never touches queued data or images."""

import json
from types import SimpleNamespace

import pytest

from agent.src.tasks.data.cold_retire import perform
from agent.src.tasks.observability.site_transfer import source_containers


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "site"
    root.mkdir()
    (root / "compose.json").write_text(
        json.dumps({"services": {"grafana": {}, "loki": {}}})
    )
    (root / "volume-grafana").mkdir()
    (root / "volume-grafana/db").write_bytes(b"dashboards retained")
    (root / "queue-archive").write_bytes(b"queue audit retained")
    rows = {
        identity: {
            "Id": identity,
            "Image": "sha256:" + "b" * 64,
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "pd-site",
                    "com.docker.compose.project.config_files": str(
                        root / "compose.json"
                    ),
                    "com.docker.compose.service": name,
                }
            },
            "State": {"Running": False, "Restarting": False, "Status": "exited"},
        }
        for name, identity in (("grafana", "a" * 64), ("loki", "c" * 64))
    }
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[1] == "ps":
            return " ".join(rows).encode()
        if argv[1] == "inspect":
            return json.dumps([rows[item] for item in argv[2:]]).encode()
        if argv[1] == "rm":
            assert len(argv) == 3
            del rows[argv[2]]
            return b""
        raise AssertionError(argv)

    return SimpleNamespace(run=run), root, rows, calls


def test_legacy_proof_and_interrupted_retirement(source):
    runtime, root, rows, calls = source
    proof = source_containers(runtime, root)
    assert proof["sourceInstanceId"] == root.name
    assert len(proof["sourceContainers"]) == 2
    original = runtime.run
    crashed = False

    def crash(argv):
        nonlocal crashed
        value = original(argv)
        if argv[1] == "rm" and not crashed:
            crashed = True
            raise RuntimeError("crash after rm")
        return value

    runtime.run = crash
    payload = {"containers": proof["sourceContainers"]}
    with pytest.raises(RuntimeError):
        perform(runtime, root, "retire-observability-source", payload)
    runtime.run = original
    assert perform(runtime, root, "retire-observability-source", payload)["retired"]
    assert rows == {}
    assert (root / "volume-grafana/db").read_bytes() == b"dashboards retained"
    assert (root / "queue-archive").read_bytes() == b"queue audit retained"
    assert not any("--force" in cmd or "-v" in cmd or "image" in cmd for cmd in calls)


@pytest.mark.parametrize(
    "drift", ["running", "image", "ownership", "service", "replacement"]
)
def test_source_retirement_refuses_foreign_drift(source, drift):
    runtime, root, rows, calls = source
    proof = source_containers(runtime, root)
    first = rows["a" * 64]
    if drift == "running":
        first["State"]["Running"] = True
    elif drift == "image":
        first["Image"] = "sha256:" + "e" * 64
    elif drift == "ownership":
        first["Config"]["Labels"]["com.docker.compose.project.config_files"] = (
            "/foreign/compose.json"
        )
    elif drift == "service":
        first["Config"]["Labels"]["com.docker.compose.service"] = "foreign"
    else:
        rows["f" * 64] = rows.pop("a" * 64)
    with pytest.raises(ValueError):
        perform(
            runtime,
            root,
            "retire-observability-source",
            {"containers": proof["sourceContainers"]},
        )
    assert not any(cmd[1] == "rm" for cmd in calls)
    assert (root / "volume-grafana/db").exists()


def test_native_task_schema_accepts_only_explicit_source_retire_action():
    from agent.src.tasks.runtime import DATA_HANDLERS, DataTask

    request = DataTask(
        taskId="retire",
        instanceId="site",
        fence=1,
        action="retire-observability-source",
        payload="{}",
    )
    assert DATA_HANDLERS[request.action] is perform
