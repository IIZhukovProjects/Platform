import hashlib
import json
import tarfile
from types import SimpleNamespace

import pytest

from agent.src.tasks.delivery import ports
from agent.src.tasks.delivery.paused import perform


def test_create_before_receipt_recovers_only_exact_expected_runtime(
    tmp_path, monkeypatch
):
    root = tmp_path / "instance"
    root.mkdir()
    exports = tmp_path / "exports"
    exports.mkdir()
    archive = exports / "snapshot.tar.gz"
    config = {
        "Config": {
            "Env": ["SECRET=fixture"],
            "User": "1001:1002",
            "Labels": {"platform.delivery.instance": "instance"},
            "Image": "original",
        },
        "HostConfig": {"NetworkMode": "bridge", "PortBindings": {}},
        "originalImage": "sha256:" + "a" * 64,
        "rootfsImage": "sha256:" + "b" * 64,
        "instanceId": "instance",
        "sourceIp": "10.77.0.1",
    }
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "container.json").write_text(json.dumps(config))
    (staging / "image.tar").write_bytes(b"mock-image")
    with tarfile.open(archive, "w:gz") as out:
        out.add(staging / "container.json", arcname="container.json")
        out.add(staging / "image.tar", arcname="image.tar")
    state, events = {}, []

    class Runtime:
        def export_info(self, path, snapshot):
            return {
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "size": path.stat().st_size,
            }

        def run(self, argv, **kwargs):
            events.append(argv)
            if argv[1] == "info":
                return json.dumps(str(tmp_path)).encode()
            assert argv[1:3] == ["image", "load"]
            return b""

        def write(self, path, text):
            value = json.loads(text)
            if path.name.endswith(".import.json"):
                events.append("intent")
                if "containerId" in value and state.get("fail", True):
                    state["fail"] = False
                    raise RuntimeError("crash after create")
            path.write_text(text)

    runtime = Runtime()
    runtime.root = tmp_path
    deployment = SimpleNamespace(
        runtime=runtime,
        root=root,
        name="canonical",
        ip="10.77.0.2",
        inspect=lambda: state.get("container"),
    )

    def create(method, path, body):
        assert "intent" in events
        events.append("create")
        state["container"] = {
            "Id": "c" * 64,
            "Image": config["rootfsImage"],
            "State": {"Running": False},
            "Config": {k: v for k, v in body.items() if k != "HostConfig"},
            "HostConfig": body["HostConfig"],
        }
        return {"Id": "c" * 64}

    monkeypatch.setattr(ports, "docker_request", create)
    request = {
        "snapshotId": "snapshot",
        "sha256": runtime.export_info(archive, "snapshot")["sha256"],
        "rootfsImageId": config["rootfsImage"],
        "archiveBound": 8 * 1024**2,
    }
    with pytest.raises(RuntimeError, match="crash"):
        perform(deployment, "delivery-paused-import", request)
    assert (
        perform(deployment, "delivery-paused-import", request)["containerId"]
        == "c" * 64
    )
    assert events.count("create") == 1
    assert state["container"]["Config"]["User"] == "1001:1002"
    state["container"]["Config"]["Env"] = ["SECRET=foreign"]
    with pytest.raises(ValueError, match="configuration"):
        perform(deployment, "delivery-paused-import", request)
    assert events.count("create") == 1
