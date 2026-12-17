import hashlib
import json
from types import SimpleNamespace

import pytest

from agent.src.tasks.data.bundles import apply_bundle
from agent.src.tasks.observability.site_transfer import probe, transfer


class Runtime:
    def __init__(self, path):
        self.root = path
        self.settings = SimpleNamespace(token="fixture")
        self.running = False
        self.commands = []

    def compose(self, root, *args):
        self.commands.append(args)
        return b"container" if self.running and args[0] == "ps" else b""

    def run(self, args):
        if args[:3] == ["docker", "image", "inspect"]:
            return json.dumps([{"Id": item} for item in args[3:]]).encode()
        return b"container" if self.running else b""

    def write(self, path, content):
        path.write_text(content)

    def export_info(self, path, identity):
        return {
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "size": path.stat().st_size,
            "snapshotId": identity,
        }


def site(path):
    path.mkdir()
    (path / "compose.json").write_text(json.dumps({"services": {"grafana": {}}}))
    (path / "volume-grafana").mkdir()
    return path


def test_transfer_preserves_stopped_site_and_refuses_overwrite(tmp_path):
    source = site(tmp_path / "source")
    runtime = Runtime(tmp_path)
    (source / "volume-grafana" / "grafana.db").write_bytes(b"orgs dashboards fixture")
    export = transfer(
        runtime, source, "snapshot-observability-site", {"snapshotId": "snapshot"}
    )
    # Same logical instance name on a different physical agent.
    target_parent = tmp_path / "target"
    target_parent.mkdir()
    target = site(target_parent / "source")
    result = transfer(
        runtime,
        target,
        "restore-observability-site",
        {"snapshotId": "snapshot", "sha256": export["sha256"]},
    )
    assert result["restored"]
    assert (
        target / "volume-grafana" / "grafana.db"
    ).read_bytes() == b"orgs dashboards fixture"
    assert (source / "volume-grafana" / "grafana.db").exists()
    assert not any(command[0] in ("up", "start") for command in runtime.commands)
    with pytest.raises(ValueError, match="checksum"):
        transfer(
            runtime,
            target,
            "restore-observability-site",
            {"snapshotId": "snapshot", "sha256": "wrong"},
        )


def test_running_site_cannot_be_snapshotted(tmp_path):
    root = site(tmp_path / "source")
    runtime = Runtime(tmp_path)
    runtime.running = True
    with pytest.raises(ValueError, match="stopped"):
        transfer(
            runtime, root, "snapshot-observability-site", {"snapshotId": "snapshot"}
        )
    assert not (tmp_path / "exports" / "snapshot.tar.gz").exists()


def test_links_are_not_archived(tmp_path):
    root = site(tmp_path / "source")
    runtime = Runtime(tmp_path)
    (root / "volume-grafana" / "escape").symlink_to("/etc/passwd")
    with pytest.raises(ValueError, match="Unsafe"):
        transfer(
            runtime, root, "snapshot-observability-site", {"snapshotId": "snapshot"}
        )


def test_staging_never_starts_containers(tmp_path, monkeypatch):
    root = tmp_path / "new-site"
    root.mkdir()
    runtime = Runtime(tmp_path)
    monkeypatch.setattr("agent.src.tasks.data.bundles.os.chown", lambda *args: None)
    result = apply_bundle(
        runtime,
        root,
        "stage-observability-site",
        {
            "files": {"compose.json": json.dumps({"services": {"grafana": {}}})},
            "directories": ["volume-grafana"],
        },
    )
    assert result == {"staged": True}
    assert all(command[0] != "up" for command in runtime.commands)


def test_isolated_probe_excludes_writers(tmp_path):
    root = site(tmp_path / "source")
    (root / "compose.json").write_text(
        json.dumps(
            {
                "services": {
                    name: {}
                    for name in (
                        "grafana",
                        "loki",
                        "prometheus",
                        "alloy",
                        "otlp",
                        "alertmanager",
                    )
                }
            }
        )
    )
    (root / "site-restore.json").write_text(
        json.dumps({"snapshotId": "one", "sha256": "x"})
    )
    runtime = Runtime(tmp_path)
    pin_fixture(root)
    result = probe(runtime, root, "probe-observability-site", {})
    assert result["services"] == ["grafana", "loki"]
    command = runtime.commands[-1]
    assert "--no-deps" in command
    assert not set(command) & {"prometheus", "alloy", "otlp", "alertmanager"}


def test_destination_nonempty_volume_is_never_replaced(tmp_path):
    root = site(tmp_path / "source")
    runtime = Runtime(tmp_path)
    (root / "volume-grafana" / "source.db").write_bytes(b"source")
    info = transfer(runtime, root, "snapshot-observability-site", {"snapshotId": "one"})
    parent = tmp_path / "target"
    parent.mkdir()
    target = site(parent / "source")
    (target / "volume-grafana" / "existing.db").write_bytes(b"keep")
    with pytest.raises(ValueError, match="empty"):
        transfer(
            runtime,
            target,
            "restore-observability-site",
            {"snapshotId": "one", "sha256": info["sha256"]},
        )
    assert (target / "volume-grafana" / "existing.db").read_bytes() == b"keep"


def test_traversal_archive_never_escapes_staging(tmp_path):
    import io
    import tarfile

    root = site(tmp_path / "source")
    runtime = Runtime(tmp_path)
    exports = tmp_path / "exports"
    exports.mkdir()
    archive = exports / "one.tar.gz"
    with tarfile.open(archive, "w:gz") as out:
        data = json.dumps(
            {"format": 1, "instanceId": "source", "volumes": ["volume-grafana"]}
        ).encode()
        entry = tarfile.TarInfo("observability-site.json")
        entry.size = len(data)
        out.addfile(entry, io.BytesIO(data))
        data = b"escape"
        entry = tarfile.TarInfo("volume-grafana/../../escape")
        entry.size = len(data)
        out.addfile(entry, io.BytesIO(data))
    info = runtime.export_info(archive, "one")
    with pytest.raises(ValueError, match="Unsafe"):
        transfer(
            runtime,
            root,
            "restore-observability-site",
            {"snapshotId": "one", "sha256": info["sha256"]},
        )
    assert not (root / "escape").exists()
    assert not (tmp_path / "escape").exists()


def test_native_wire_actions_have_handlers():
    from agent.src.tasks.runtime import DATA_HANDLERS, DataTask

    for action in (
        "stage-observability-site",
        "snapshot-observability-site",
        "restore-observability-site",
        "probe-observability-site",
    ):
        request = DataTask(
            taskId="one", instanceId="obs-primary", fence=1, action=action, payload="{}"
        )
        assert callable(DATA_HANDLERS[request.action])


def test_monitoring_probe_validates_only_and_never_starts_evaluator(tmp_path):
    root = site(tmp_path / "monitor")
    (root / "compose.json").write_text(
        json.dumps(
            {
                "services": {
                    name: {} for name in ("prometheus", "alertmanager", "blackbox")
                }
            }
        )
    )
    (root / "site-restore.json").write_text(
        json.dumps({"snapshotId": "test", "sha256": "a" * 64})
    )
    runtime = Runtime(tmp_path)
    pin_fixture(root)
    result = probe(runtime, root, "probe-observability-site", {})
    assert result["configurationValidated"] and not result["ingestionStarted"]
    assert ("config", "--quiet") in runtime.commands
    assert not any(command[0] in ("up", "start") for command in runtime.commands)


def test_idle_collector_retirement_requires_empty_stopped_storage(tmp_path):
    from agent.src.tasks.observability.collector_retirement import retire

    root = tmp_path / "collector"
    root.mkdir()
    (root / "compose.json").write_text(json.dumps({"services": {"host-collector": {}}}))
    (root / "volume-host-collector").mkdir()
    runtime = Runtime(tmp_path)
    assert retire(runtime, root, "retire-observability-collector", {})["drained"]
    # Even a zero-byte WAL/cursor is not a proof of successful delivery.
    (root / "volume-host-collector" / "queue.db").touch()
    with pytest.raises(ValueError, match="WAL/cursors"):
        retire(runtime, root, "retire-observability-collector", {})
    (root / "volume-host-collector" / "queue.db").unlink()
    runtime.running = True
    with pytest.raises(ValueError, match="stopped"):
        retire(runtime, root, "retire-observability-collector", {})


def test_footprint_estimate_accounts_for_restore_archive_and_service_limits(tmp_path):
    from agent.src.tasks.observability.footprint import footprint

    root = site(tmp_path / "source")
    (root / "compose.json").write_text(
        json.dumps({"services": {"grafana": {"mem_limit": "384m"}}})
    )
    (root / "volume-grafana" / "db").write_bytes(b"1234567")
    result = footprint(root)
    assert result["dataBytes"] == 7 and result["memory"] == 384 * 1024**2
    assert result["disk"] >= 3 * result["dataBytes"] and result["cpu"] > 0
    (root / "volume-grafana" / "link").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="Unsafe"):
        footprint(root)


def pin_fixture(root):
    value = json.loads((root / "compose.json").read_text())
    images = {name: "sha256:" + "a" * 64 for name in value["services"]}
    for name, service in value["services"].items():
        service.update(image=images[name], pull_policy="never")
    (root / "compose.json").write_text(json.dumps(value))
    (root / "observability-image-pins.json").write_text(
        json.dumps({"services": images, "allowedRefs": images})
    )


def multi_volume_fixture(tmp_path):
    runtime = Runtime(tmp_path)
    source = site(tmp_path / "source")
    (source / "volume-grafana/db").write_bytes(b"dashboards")
    (source / "volume-otlp-journal").mkdir()
    (source / "volume-otlp-journal/receipts").write_bytes(b"accepted queue and audit")
    (source / "volume-host-collector").mkdir()
    exported = transfer(runtime, source, "snapshot-observability-site", {"snapshotId": "snapshot"})
    parent = tmp_path / "destination"
    parent.mkdir()
    target = site(parent / "source")
    (target / "volume-otlp-journal").mkdir()
    (target / "volume-host-collector").mkdir()
    (target / "fence").write_text("7")
    return runtime, source, target, {"snapshotId": "snapshot", "sha256": exported["sha256"]}


def test_powerloss_after_first_volume_rename_resumes_exact_install(tmp_path, monkeypatch):
    from agent.src.tasks.observability import site_transfer as module
    runtime, source, target, payload = multi_volume_fixture(tmp_path)
    replace = module.os.replace
    renamed = []
    def crash(staged, destination):
        replace(staged, destination)
        if destination.parent == target and destination.name.startswith("volume-"):
            renamed.append(destination)
            if len(renamed) == 1:
                raise RuntimeError("crash after first volume rename")
    monkeypatch.setattr(module.os, "replace", crash)
    with pytest.raises(RuntimeError):
        transfer(runtime, target, "restore-observability-site", payload)
    assert (target / "site-restore-intent.json").exists()
    assert not (target / "site-restore.json").exists()
    assert (target / ".site-restore-staging").exists()
    monkeypatch.setattr(module.os, "replace", replace)
    (target / "fence").write_text("8")
    assert transfer(runtime, target, "restore-observability-site", payload)["restored"]
    assert (target / "volume-otlp-journal/receipts").read_bytes() == b"accepted queue and audit"
    assert (source / "volume-otlp-journal/receipts").read_bytes() == b"accepted queue and audit"
    assert transfer(runtime, target, "restore-observability-site", payload)["unchanged"]
    (target / "volume-otlp-journal/receipts").write_bytes(b"foreign")
    with pytest.raises(ValueError, match="drifted"):
        transfer(runtime, target, "restore-observability-site", payload)


def test_data_and_directory_persistence_precede_success_marker(tmp_path, monkeypatch):
    from agent.src.tasks.observability import site_transfer as module
    runtime, source, target, payload = multi_volume_fixture(tmp_path)
    events = []
    persist, durable, sync = module.persist_tree, module.durable_json, module.sync_path
    def tree(path, limit):
        persist(path, limit)
        events.append(("tree", path.name))
    def record(path, value):
        durable(path, value)
        events.append(("marker", path.name))
    def barrier(path, **kwargs):
        sync(path, **kwargs)
        events.append(("dir", str(path)))
    monkeypatch.setattr(module, "persist_tree", tree)
    monkeypatch.setattr(module, "durable_json", record)
    monkeypatch.setattr(module, "sync_path", barrier)
    transfer(runtime, target, "restore-observability-site", payload)
    intent = events.index(("marker", "site-restore-intent.json"))
    success = events.index(("marker", "site-restore.json"))
    assert len([item for item in events[:intent] if item[0] == "tree"]) == 3
    assert ("dir", str(target)) in events[intent:success]
    proof = json.loads((target / "site-restore-intent.json").read_text())
    assert proof["generation"] == 7
    assert proof["instanceId"] == source.name
    assert set(proof["volumes"]) == {"volume-grafana", "volume-host-collector", "volume-otlp-journal"}


@pytest.fixture(autouse=True)
def snapshot_source_identity(monkeypatch):
    monkeypatch.setattr("agent.src.tasks.observability.site_transfer.source_containers",
        lambda runtime, root: {"sourceInstanceId": root.name, "sourceContainers": [{"id": "a" * 64, "image": "sha256:" + "b" * 64}]})
def test_native_fence_probe_never_creates_or_follows_unsafe_state(tmp_path):
    from agent.src.tasks.observability.footprint import current_fence

    missing = tmp_path / "not-installed"
    assert current_fence(missing) == 0 and not missing.exists()
    root = site(tmp_path / "source")
    (root / "fence").write_text("17000001")
    assert current_fence(root) == 17000001
    (root / "fence").unlink()
    (root / "fence").symlink_to(tmp_path / "secret")
    with pytest.raises(ValueError, match="Unsafe"):
        current_fence(root)
