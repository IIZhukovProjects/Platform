import copy
from types import SimpleNamespace
import pytest
from agent.src.tasks.delivery.paused import stopped


def fixture(tmp_path):
    info = {"Id": "a" * 64, "Image": "sha256:" + "b" * 64, "State": {"Running": False, "Restarting": False}, "HostConfig": {"NetworkMode": "bridge"}, "Mounts": []}
    return SimpleNamespace(inspect=lambda: copy.deepcopy(info), root=tmp_path), info, {"expectedContainerId": info["Id"], "expectedImageId": info["Image"]}


def test_stopped_proof_is_read_only(tmp_path):
    deployment, info, proof = fixture(tmp_path)
    assert stopped(deployment, proof) == info
    assert not hasattr(deployment, "runtime")


@pytest.mark.parametrize("change", ["running", "image", "privileged", "volume", "namespace"])
def test_unsafe_runtime_refused(tmp_path, change):
    deployment, info, proof = fixture(tmp_path)
    if change == "running": info["State"]["Running"] = True
    if change == "image": info["Image"] = "sha256:" + "c" * 64
    if change == "privileged": info["HostConfig"]["Privileged"] = True
    if change == "volume": info["Mounts"] = [{"Type": "volume"}]
    if change == "namespace": info["HostConfig"]["NetworkMode"] = "host"
    with pytest.raises(ValueError): stopped(deployment, proof)


def test_only_owned_gateway_mount_allowed(tmp_path):
    deployment, info, proof = fixture(tmp_path)
    conf = tmp_path / "nginx.conf"
    conf.write_text("events {}")
    info["Mounts"] = [{"Type": "bind", "Source": str(conf), "Destination": "/platform/nginx.conf", "RW": False}]
    assert stopped(deployment, proof) == info
    info["Mounts"][0]["RW"] = True
    with pytest.raises(ValueError): stopped(deployment, proof)


def test_export_preserves_frozen_user_config_and_never_starts(tmp_path):
    import json
    import tarfile
    from pathlib import Path
    from agent.src.tasks.delivery.paused import perform
    deployment, info, proof = fixture(tmp_path / "instance")
    deployment.root.mkdir()
    deployment.ip = "10.20.0.2"
    info["Config"] = {"User": "1001:1002", "Env": ["SECRET=fixture-only"], "Labels": {"platform.delivery.instance": "instance"}, "Entrypoint": ["/bin/server"]}
    commands = []
    class Runtime:
        root = tmp_path / "runtime"
        def run(self, argv, **kwargs):
            commands.append(argv)
            if argv[1] == "commit": return ("sha256:" + "c" * 64).encode()
            if argv[1:3] == ["image", "save"]:
                Path(argv[4]).write_bytes(b"mock-docker-image")
                return b""
            raise AssertionError(argv)
        def write(self, path, text): Path(path).write_text(text)
        def export_info(self, path, snapshot):
            import hashlib
            return {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "size": path.stat().st_size}
    deployment.runtime = Runtime()
    deployment.runtime.root.mkdir()
    result = perform(deployment, "delivery-paused-export", {**proof, "snapshotId": "frozen"})
    assert result["originalImageId"] == info["Image"]
    assert "SECRET" not in str(result)
    with tarfile.open(deployment.runtime.root / "exports/frozen.tar.gz") as archive:
        manifest = json.load(archive.extractfile("container.json"))
    assert manifest["Config"] == info["Config"]
    assert manifest["Config"]["User"] == "1001:1002"
    assert all("start" not in argv and "run" not in argv and "stop" not in argv for argv in commands)
    assert (deployment.runtime.root / "exports/frozen.tar.gz").stat().st_mode & 0o777 == 0o600
    with pytest.raises(ValueError, match="exists"):
        perform(deployment, "delivery-paused-export", {**proof, "snapshotId": "frozen"})
