import json
from types import SimpleNamespace

import pytest

from agent.src.tasks import platform_relay as relay


def fixture(tmp_path, monkeypatch):
    runtime_id = "ctl-" + "a" * 16
    directory = tmp_path / "installation/mesh-api"
    directory.mkdir(parents=True)
    path = directory / "nginx.conf"
    path.write_bytes(relay.configuration("10.77.0.1", ["10.77.0.2", "10.77.0.4"]))
    row = {"Image": next(iter(relay.TRUSTED_IMAGES)), "Config": {}, "HostConfig": {}, "Mounts": []}
    expected = {"id": "a" * 64, "fingerprint": relay.fingerprint(row), "runtimeId": runtime_id, "upstreams": ["10.77.0.2", "10.77.0.4"]}
    commands = []
    def run(argv, **kwargs):
        commands.append(argv)
        return json.dumps([row]).encode() if argv[:2] == ["docker", "inspect"] else b""
    def write(file, text):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    runtime = SimpleNamespace(root=tmp_path / "agent", run=run, write=write)
    monkeypatch.setattr(relay, "native_request", lambda *args: {"project": "pd-" + runtime_id, "installationRoot": str(directory.parent), "target": {"mesh": "10.77.0.1"}})
    def inspect(*args):
        return {**expected, "upstreams": ["10.77.0.3", "10.77.0.4"] if b"server 10.77.0.3:" in path.read_bytes() else expected["upstreams"]}
    monkeypatch.setattr(relay, "native_inspect", inspect)
    return runtime, path, expected, commands


def test_owned_relay_retargets_only_selected_upstream_and_replays_receipt(tmp_path, monkeypatch):
    runtime, path, proof, commands = fixture(tmp_path, monkeypatch)
    body = {"migrationId": "mig_fixture", "proof": proof, "sourceMesh": "10.77.0.2", "targetMesh": "10.77.0.3"}
    assert relay.native_retarget(runtime, body)["upstreams"] == ["10.77.0.3", "10.77.0.4"]
    assert path.read_bytes() == relay.configuration("10.77.0.1", ["10.77.0.3", "10.77.0.4"])
    assert relay.native_retarget(runtime, body)["upstreams"] == ["10.77.0.3", "10.77.0.4"]
    assert sum(argv[:2] == ["docker", "restart"] for argv in commands) == 1
    assert all("wg" not in argv for argv in commands)


def test_relay_changed_approval_never_restarts_or_overwrites(tmp_path, monkeypatch):
    runtime, path, proof, commands = fixture(tmp_path, monkeypatch)
    before = path.read_bytes()
    body = {"migrationId": "mig_fixture", "proof": {**proof, "fingerprint": "foreign"}, "sourceMesh": "10.77.0.2", "targetMesh": "10.77.0.3"}
    with pytest.raises(ValueError):
        relay.native_retarget(runtime, body)
    assert path.read_bytes() == before
    assert not any(argv[:2] == ["docker", "restart"] for argv in commands)


def test_private_hub_cannot_be_its_own_upstream(tmp_path, monkeypatch):
    runtime, path, proof, commands = fixture(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        relay.native_retarget(runtime, {"migrationId": "mig_fixture", "proof": proof, "sourceMesh": "10.77.0.2", "targetMesh": "10.77.0.1"})
    assert not commands
