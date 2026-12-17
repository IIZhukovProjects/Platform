import copy
from types import SimpleNamespace

import pytest

from agent.src.tasks.delivery.paused import stopped


def fixture(tmp_path):
    info = {
        "Id": "a" * 64,
        "Image": "sha256:" + "b" * 64,
        "State": {"Running": False, "Restarting": False},
        "HostConfig": {"NetworkMode": "bridge"},
        "Mounts": [],
    }
    return (
        SimpleNamespace(inspect=lambda: copy.deepcopy(info), root=tmp_path),
        info,
        {"expectedContainerId": info["Id"], "expectedImageId": info["Image"]},
    )


def test_stopped_proof_is_read_only(tmp_path):
    deployment, info, proof = fixture(tmp_path)
    assert stopped(deployment, proof) == info
    assert not hasattr(deployment, "runtime")


@pytest.mark.parametrize(
    "change", ["running", "image", "privileged", "volume", "namespace"]
)
def test_unsafe_runtime_refused(tmp_path, change):
    deployment, info, proof = fixture(tmp_path)
    if change == "running":
        info["State"]["Running"] = True
    if change == "image":
        info["Image"] = "sha256:" + "c" * 64
    if change == "privileged":
        info["HostConfig"]["Privileged"] = True
    if change == "volume":
        info["Mounts"] = [{"Type": "volume"}]
    if change == "namespace":
        info["HostConfig"]["NetworkMode"] = "host"
    with pytest.raises(ValueError):
        stopped(deployment, proof)


def test_only_owned_gateway_mount_allowed(tmp_path):
    deployment, info, proof = fixture(tmp_path)
    conf = tmp_path / "nginx.conf"
    conf.write_text("events {}")
    info["Mounts"] = [
        {
            "Type": "bind",
            "Source": str(conf),
            "Destination": "/platform/nginx.conf",
            "RW": False,
        }
    ]
    assert stopped(deployment, proof) == info
    info["Mounts"][0]["RW"] = True
    with pytest.raises(ValueError):
        stopped(deployment, proof)


@pytest.mark.parametrize("crash", [False, True])
def test_export_preserves_frozen_user_config_and_never_starts(
    tmp_path, monkeypatch, crash
):
    import json
    import tarfile
    from pathlib import Path

    from agent.src.tasks.delivery.paused import perform

    deployment, info, proof = fixture(tmp_path / "instance")
    deployment.root.mkdir()
    deployment.ip = "10.20.0.2"
    info["Config"] = {
        "User": "1001:1002",
        "Env": ["SECRET=fixture-only"],
        "Labels": {"platform.delivery.instance": "instance"},
        "Entrypoint": ["/bin/server"],
    }
    commands = []
    failed = [False]
    order = []
    import os

    from agent.src.tasks.delivery import paused_durable

    old_replace, old_sync, old_dir = (
        os.replace,
        paused_durable.sync_file,
        paused_durable.sync_directory,
    )

    def replacing(source, target):
        if str(target).endswith("frozen.tar.gz"):
            intent = json.loads((deployment.root / "frozen.export.json").read_text())
            assert intent["sha256"] and intent["size"]
            assert "sync-file" in order
            order.append("rename")
        return old_replace(source, target)

    def syncing(path):
        order.append("sync-file")
        return old_sync(path)

    def directory(path):
        if "rename" in order:
            order.append("sync-directory-after-rename")
        return old_dir(path)

    monkeypatch.setattr(os, "replace", replacing)
    monkeypatch.setattr(paused_durable, "sync_file", syncing)
    monkeypatch.setattr(paused_durable, "sync_directory", directory)

    class Runtime:
        root = tmp_path / "runtime"

        def run(self, argv, **kwargs):
            commands.append(argv)
            if argv[1] == "info":
                return json.dumps(str(tmp_path)).encode()
            if argv[1:3] == ["inspect", "--size"]:
                return json.dumps([{**info, "SizeRw": 10, "SizeRootFs": 20}]).encode()
            if argv[1:3] == ["image", "inspect"]:
                return json.dumps([{"Id": info["Image"], "Size": 20}]).encode()
            if argv[1] == "commit":
                return ("sha256:" + "c" * 64).encode()
            if argv[1:3] == ["image", "save"]:
                Path(argv[4]).write_bytes(b"mock-docker-image")
                return b""
            raise AssertionError(argv)

        def write(self, path, text):
            Path(path).write_text(text)

        def export_info(self, path, snapshot):
            import hashlib

            if path.name == "frozen.tar.gz" and crash and not failed[0]:
                failed[0] = True
                raise RuntimeError("crash after archive rename")
            return {
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "size": path.stat().st_size,
            }

    deployment.runtime = Runtime()
    deployment.runtime.root.mkdir()
    if crash:
        with pytest.raises(RuntimeError, match="crash"):
            perform(
                deployment,
                "delivery-paused-export",
                {**proof, "snapshotId": "frozen", "archiveBound": 8 * 1024**2},
            )
    result = perform(
        deployment,
        "delivery-paused-export",
        {**proof, "snapshotId": "frozen", "archiveBound": 8 * 1024**2},
    )
    assert "sync-directory-after-rename" in order
    assert sum(argv[1] == "commit" for argv in commands) == 1
    assert result["originalImageId"] == info["Image"]
    assert "SECRET" not in str(result)
    with tarfile.open(deployment.runtime.root / "exports/frozen.tar.gz") as archive:
        manifest = json.load(archive.extractfile("container.json"))
    assert manifest["Config"] == info["Config"]
    assert manifest["Config"]["User"] == "1001:1002"
    assert all(
        "start" not in argv and "run" not in argv and "stop" not in argv
        for argv in commands
    )
    assert (
        deployment.runtime.root / "exports/frozen.tar.gz"
    ).stat().st_mode & 0o777 == 0o600
    assert (
        perform(
            deployment,
            "delivery-paused-export",
            {**proof, "snapshotId": "frozen", "archiveBound": 8 * 1024**2},
        )
        == result
    )


def test_import_checksum_refusal_has_no_docker_action(tmp_path):
    from agent.src.tasks.delivery.paused import perform

    deployment, _, _ = fixture(tmp_path / "instance")
    deployment.root.mkdir()
    commands = []
    (tmp_path / "exports").mkdir()
    (tmp_path / "exports" / "fixture.tar.gz").write_bytes(b"fixture")
    deployment.runtime = SimpleNamespace(
        root=tmp_path,
        export_info=lambda *a: {"sha256": "a" * 64, "size": 1},
        run=lambda *a, **k: commands.append(a),
    )
    with pytest.raises(ValueError, match="checksum"):
        perform(
            deployment,
            "delivery-paused-import",
            {"snapshotId": "fixture", "sha256": "b" * 64},
        )
    assert commands == []


def test_retire_rejects_replaced_source_and_is_idempotent_when_missing(tmp_path):
    from agent.src.tasks.delivery.paused import perform

    deployment, _, proof = fixture(tmp_path)
    commands = []
    deployment.runtime = SimpleNamespace(
        root=tmp_path, run=lambda *a, **k: commands.append(a)
    )
    with pytest.raises(ValueError, match="identity"):
        perform(
            deployment,
            "delivery-paused-retire",
            {**proof, "expectedContainerId": "f" * 64, "snapshotId": "fixture"},
        )
    assert commands == []
    deployment.inspect = lambda: None
    assert perform(
        deployment, "delivery-paused-retire", {**proof, "snapshotId": "fixture"}
    )["containerRemoved"]
    assert commands == []
