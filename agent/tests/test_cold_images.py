"""Engine archive cannot select a mutable tag or start a container."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from agent.src.tasks.data import cold_images

IMAGE = "sha256:" + "a" * 64


def test_exact_images_are_loaded_and_verified_without_startup(tmp_path):
    root = tmp_path / "instance"
    root.mkdir()
    exports = tmp_path / "exports"
    exports.mkdir()
    archive = exports / "snapshot.tar.gz"
    archive.write_bytes(b"checked-docker-archive")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1:3] == ["image", "inspect"]:
            return json.dumps([{"Id": IMAGE}]).encode()
        return b""

    runtime = SimpleNamespace(
        root=tmp_path,
        run=run,
        export_info=lambda path, identity: {
            "snapshotId": identity,
            "size": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        },
    )
    payload = {
        "snapshotId": "snapshot",
        "expectedImages": [IMAGE],
        "maxBytes": 1024,
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
    }
    assert cold_images.perform(runtime, root, "cold-image-import", payload)["loaded"]
    assert [argv[1:3] for argv in calls] == [["image", "load"], ["image", "inspect"]]
    payload["sha256"] = "0" * 64
    calls.clear()
    with pytest.raises(ValueError, match="checksum"):
        cold_images.perform(runtime, root, "cold-image-import", payload)
    assert calls == []
