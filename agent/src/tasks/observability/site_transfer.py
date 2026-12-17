"""Offline, bounded observability site snapshots; never restart the source."""

import json
import os
import shutil
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from ..validation import safe

DIRECTORIES = frozenset(
    {
        "volume-grafana",
        "volume-prometheus",
        "volume-loki",
        "volume-tempo",
        "volume-mimir",
        "volume-otlp-journal",
        "volume-host-collector",
        "volume-alertmanager",
        "volume-logs",
        "volume-metrics",
    }
)
MAX_BYTES = 64 * 1024**3
MAX_MEMBERS = 1000000
MANIFEST = "observability-site.json"


def stopped(runtime, root):
    config = json.loads((root / "compose.json").read_text())
    services = config.get("services", {})
    if not services or not any(
        name in services
        for name in (
            "grafana",
            "alertmanager",
            "alloy",
            "host-collector",
            "collector",
            "metrics",
            "logs",
        )
    ):
        raise ValueError("Not an observability instance")
    running = runtime.compose(root, "ps", "--status", "running", "--quiet").strip()
    orphan_running = runtime.run(
        [
            "docker",
            "ps",
            "--quiet",
            "--filter",
            "label=com.docker.compose.project=pd-" + root.name,
        ]
    ).strip()
    if running or orphan_running:
        raise ValueError("Observability transfer requires all services stopped")


def volume_names(root):
    result = []
    for path in root.iterdir():
        if path.name.startswith("volume-"):
            if path.name not in DIRECTORIES or path.is_symlink() or not path.is_dir():
                raise ValueError("Unknown or unsafe observability volume")
            result.append(path.name)
    if not result:
        raise ValueError("Observability volumes missing")
    return sorted(result)


def transfer(runtime, root, action, payload):
    snapshot = safe(payload["snapshotId"])
    archive = runtime.root / "exports" / (snapshot + ".tar.gz")
    archive.parent.mkdir(mode=0o700, exist_ok=True)
    if archive.is_symlink():
        raise ValueError("Unsafe observability snapshot path")
    if action == "snapshot-observability-site":
        stopped(runtime, root)
        names = volume_names(root)
        marker = {"format": 1, "instanceId": root.name, "volumes": names}
        if archive.exists():
            # Snapshot identities are immutable. Never replace a previous export.
            with tarfile.open(archive, "r:gz") as old:
                info = old.extractfile(MANIFEST)
                if info is None or json.load(info) != marker:
                    raise ValueError("Snapshot identity belongs to another instance")
            return runtime.export_info(archive, snapshot)
        count = size = 0

        def bounded(entry):
            nonlocal count, size
            count += 1
            size += entry.size
            if (
                not (entry.isdir() or entry.isfile())
                or count > MAX_MEMBERS
                or size > MAX_BYTES
                or entry.mode & 0o7000
            ):
                raise ValueError("Unsafe or oversized observability snapshot")
            return entry

        with tempfile.TemporaryDirectory(dir=archive.parent) as folder:
            stage = Path(folder)
            (stage / MANIFEST).write_text(json.dumps(marker))
            temporary = stage / "snapshot.tar.gz"
            with tarfile.open(temporary, "w:gz", compresslevel=1) as output:
                output.add(stage / MANIFEST, arcname=MANIFEST)
                for name in names:
                    output.add(root / name, arcname=name, filter=bounded)
            temporary.chmod(0o600)
            with temporary.open("rb") as stream:
                os.fsync(stream.fileno())
            os.replace(temporary, archive)
        return runtime.export_info(archive, snapshot)
    stopped(runtime, root)
    digest = runtime.export_info(archive, snapshot)["sha256"]
    if digest != payload["sha256"]:
        raise ValueError("Observability snapshot checksum differs")
    marker = root / "site-restore.json"
    expected = {"snapshotId": snapshot, "sha256": digest}
    if marker.is_file():
        if json.loads(marker.read_text()) == expected:
            return {"restored": True, "unchanged": True, "sha256": digest}
        raise ValueError("Another observability snapshot was restored")
    names = volume_names(root)
    if any(any((root / name).iterdir()) for name in names):
        raise ValueError("Destination volumes must be empty and stopped")
    with tempfile.TemporaryDirectory(dir=root) as folder:
        stage = Path(folder)
        total = count = 0
        seen = set()
        metadata = []
        with tarfile.open(archive, "r|gz") as source:
            member = source.next()
            if (
                not member
                or member.name != MANIFEST
                or member.size > 4096
                or not member.isfile()
            ):
                raise ValueError("Invalid observability snapshot manifest")
            with source.extractfile(member) as reader:
                manifest = json.load(reader)
            if manifest != {"format": 1, "instanceId": root.name, "volumes": names}:
                raise ValueError("Snapshot instance or volume layout differs")
            for member in iter(source.next, None):
                relative = PurePosixPath(member.name)
                total += member.size
                count += 1
                if (
                    relative.is_absolute()
                    or ".." in relative.parts
                    or not relative.parts
                    or relative.parts[0] not in names
                    or member.name in seen
                    or total > MAX_BYTES
                    or count > MAX_MEMBERS
                    or not (member.isfile() or member.isdir())
                    or member.mode & 0o7000
                    or member.size < 0
                    or member.uid >= 2**32 - 1
                    or member.gid >= 2**32 - 1
                    or member.uid < 0
                    or member.gid < 0
                ):
                    raise ValueError("Unsafe observability snapshot entry")
                seen.add(member.name)
                destination = stage.joinpath(*relative.parts)
                if member.isdir():
                    destination.mkdir(mode=0o700)
                else:
                    with (
                        source.extractfile(member) as reader,
                        destination.open("xb") as writer,
                    ):
                        shutil.copyfileobj(reader, writer, 1024 * 1024)
                metadata.append((destination, member.uid, member.gid, member.mode))
        if any(not (stage / name).is_dir() for name in names):
            raise ValueError("Incomplete observability snapshot")
        for destination, uid, gid, mode in reversed(metadata):
            os.chown(destination, uid, gid)
            destination.chmod(mode)
        # Record intent before installing directories. A crash cannot retry into
        # half-populated data. The retained archive provides manual recovery.
        runtime.write(marker, json.dumps({**expected, "phase": "installing"}))
        for name in names:
            (root / name).rmdir()
            (stage / name).rename(root / name)
        runtime.write(marker, json.dumps(expected))
    return {"restored": True, "sha256": digest}


def probe(runtime, root, action, payload):
    """Start restored storage/readers only; collector/OTLP/evaluator stay off."""
    if payload:
        raise ValueError("Probe takes no caller-selected services")
    marker = json.loads((root / "site-restore.json").read_text())
    if set(marker) != {"snapshotId", "sha256"}:
        raise ValueError("Site restore did not complete")
    from .images import verify_probe

    verify_probe(runtime, root)
    config = json.loads((root / "compose.json").read_text())
    services = sorted(set(config["services"]) & {"grafana", "loki", "tempo", "mimir"})
    if not services:
        names = set(config.get("services", {}))
        if names == {"prometheus", "alertmanager", "blackbox"}:
            stopped(runtime, root)
            runtime.compose(root, "config", "--quiet")
            return {
                "ready": True,
                "services": [],
                "ingestionStarted": False,
                "configurationValidated": True,
            }
        raise ValueError("No isolated storage readers available")
    # No dependencies: starting a reader may not start OTLP, collection or rules.
    runtime.compose(
        root,
        "up",
        "--detach",
        "--no-deps",
        "--wait",
        "--wait-timeout",
        "180",
        *services,
    )
    return {"ready": True, "services": services, "ingestionStarted": False}
