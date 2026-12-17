import hashlib
import io
import json
import tarfile
from types import SimpleNamespace

import pytest

from agent.src.tasks.data.bundles import control_bundle
from agent.src.tasks.observability import images

IMAGE = "sha256:" + "a" * 64


class Runtime:
    def __init__(self):
        self.commands = []

    def write(self, path, text):
        path.write_text(text)

    def run(self, args):
        self.commands.append(args)
        if args[:3] == ["docker", "image", "inspect"]:
            return json.dumps([{"Id": value} for value in args[3:]]).encode()
        raise AssertionError(args)

    def compose(self, root, *args):
        self.commands.append(args)


def bundle():
    return {
        "files": {
            "compose.json": json.dumps(
                {"services": {"grafana": {"image": "grafana:latest"}}}
            )
        },
        "migrationImageProof": {"services": {"grafana": IMAGE}},
    }


def test_stage_pins_source_identity_and_disallows_tag_change(tmp_path):
    runtime = Runtime()
    result = images.pin_apply(runtime, tmp_path, bundle(), loaded=False)
    service = json.loads(result["files"]["compose.json"])["services"]["grafana"]
    assert service == {"image": IMAGE, "pull_policy": "never"}
    changed = bundle()
    changed.pop("migrationImageProof")
    changed["files"]["compose.json"] = json.dumps(
        {"services": {"grafana": {"image": "grafana:new"}}}
    )
    with pytest.raises(ValueError, match="explicit upgrade"):
        images.pin_apply(runtime, tmp_path, changed, loaded=False)
    assert not runtime.commands


def test_restored_data_cannot_start_with_current_tags_or_missing_proof(tmp_path):
    runtime = Runtime()
    (tmp_path / "site-restore.json").write_text("{}")
    value = bundle()
    value.pop("migrationImageProof")
    (tmp_path / "compose.json").write_text(value["files"]["compose.json"])
    with pytest.raises(ValueError, match="immutable engine pins"):
        images.pin_apply(runtime, tmp_path, value, loaded=True)
    with pytest.raises(ValueError, match="pinned"):
        control_bundle(runtime, tmp_path, "start", {})
    assert not runtime.commands


def test_probe_requires_exact_loaded_image_and_never_pull(tmp_path):
    runtime = Runtime()
    value = images.pin_apply(runtime, tmp_path, bundle(), loaded=False)
    (tmp_path / "compose.json").write_text(value["files"]["compose.json"])
    images.verify_probe(runtime, tmp_path)
    assert runtime.commands == [["docker", "image", "inspect", IMAGE]]
    config = json.loads((tmp_path / "compose.json").read_text())
    config["services"]["grafana"]["image"] = "grafana:latest"
    (tmp_path / "compose.json").write_text(json.dumps(config))
    with pytest.raises(ValueError, match="mutable or changed"):
        images.verify_probe(runtime, tmp_path)


def test_source_descriptor_uses_container_image_not_mutable_ref(tmp_path):
    image = "sha256:" + "c" * 64
    (tmp_path / "compose.json").write_text(
        json.dumps({"services": {"prometheus": {"image": "prom:latest"}}})
    )

    def run(args):
        if args[:2] == ["docker", "info"]:
            return b'[["Backing Filesystem", "extfs"]]'
        if args[:2] == ["docker", "ps"]:
            return b"aaaaaaaaaaaa"
        if args[:2] == ["docker", "inspect"]:
            return json.dumps(
                [
                    {
                        "Image": image,
                        "State": {"Running": False, "Restarting": False},
                        "Config": {
                            "Image": "prom:old",
                            "Labels": {
                                "com.docker.compose.project": "pd-" + tmp_path.name,
                                "com.docker.compose.service": "prometheus",
                                "com.docker.compose.project.config_files": str(
                                    tmp_path / "compose.json"
                                ),
                            },
                        },
                    }
                ]
            ).encode()
        return json.dumps([{"Id": image, "Size": 1234}]).encode()

    proof = images.describe(SimpleNamespace(run=run), tmp_path, stopped=True)
    assert proof["services"] == {"prometheus": image} and proof["imageBytes"] == 1234


def test_import_refuses_tagged_archive_before_docker_load(tmp_path):
    config = b"configuration fixture"
    image = "sha256:" + hashlib.sha256(config).hexdigest()
    folder = tmp_path / "exports"
    folder.mkdir()
    path = folder / "one.tar.gz"
    with tarfile.open(path, "w:") as out:
        for name, data in [
            (
                "manifest.json",
                json.dumps(
                    [
                        {
                            "Config": "config.json",
                            "RepoTags": ["other-app:latest"],
                            "Layers": [],
                        }
                    ]
                ).encode(),
            ),
            ("config.json", config),
        ]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            out.addfile(info, io.BytesIO(data))
    runtime = Runtime()
    runtime.root = tmp_path
    runtime.export_info = lambda path, snapshot: {
        "size": path.stat().st_size,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "snapshotId": snapshot,
    }
    payload = {
        "snapshotId": "one",
        "sha256": runtime.export_info(path, "one")["sha256"],
        "expectedImages": {"prometheus": image},
        "maxBytes": 1000000,
    }
    with pytest.raises(ValueError, match="shared Docker tags"):
        images.perform(runtime, tmp_path, "import-observability-images", payload)
    assert runtime.commands == []


def test_build_directive_cannot_bypass_preserved_engines():
    files = {
        "compose.json": json.dumps(
            {"services": {"grafana": {"image": "grafana:latest", "build": "."}}}
        )
    }
    with pytest.raises(ValueError, match="build directives"):
        images.pin_files(files, {"grafana": IMAGE})


def test_containerd_archive_profile_is_rejected_before_stopping_source(tmp_path):
    (tmp_path / "compose.json").write_text(
        json.dumps({"services": {"grafana": {"image": "grafana:latest"}}})
    )
    calls = []

    def run(args):
        calls.append(args)
        return b'[["driver-type", "io.containerd.snapshotter.v1"]]'

    with pytest.raises(ValueError, match="classic Docker archive"):
        images.describe(SimpleNamespace(run=run), tmp_path)
    assert len(calls) == 1 and calls[0][:2] == ["docker", "info"]
