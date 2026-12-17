"""Offline, bounded observability site snapshots; never restart the source."""

import json
import os
import re
import shutil
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from ..data.cold_archive import durable_json, persist_tree, sync_path, tree_proof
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
            return {
                **runtime.export_info(archive, snapshot),
                **source_containers(runtime, root),
            }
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
            sync_path(archive.parent, directory=True)
        return {
            **runtime.export_info(archive, snapshot),
            **source_containers(runtime, root),
        }
    stopped(runtime, root)
    digest = runtime.export_info(archive, snapshot)["sha256"]
    if digest != payload["sha256"]:
        raise ValueError("Observability snapshot checksum differs")
    marker = root / "site-restore.json"
    expected = {"snapshotId": snapshot, "sha256": digest}
    intent = root / "site-restore-intent.json"
    if intent.is_file():
        return finish_install(root, expected, marker, intent)
    if marker.exists():
        raise ValueError("Observability restore marker lacks an installation proof")
    names = volume_names(root)
    if any(any((root / name).iterdir()) for name in names):
        raise ValueError("Destination volumes must be empty and stopped")
    stage = root / ".site-restore-staging"
    if stage.exists() or stage.is_symlink():
        raise ValueError(
            "Unowned observability restore staging requires reconciliation"
        )
    stage.mkdir(mode=0o700)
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
    proofs = {name: tree_proof(stage / name, MAX_BYTES) for name in names}
    for name in names:
        persist_tree(stage / name, MAX_BYTES)
    sync_path(stage, directory=True)
    generation = int((root / "fence").read_text()) if (root / "fence").exists() else 0
    durable_json(
        intent,
        {
            **expected,
            "instanceId": root.name,
            "generation": generation,
            "volumes": proofs,
            "phase": "installing",
        },
    )
    return finish_install(root, expected, marker, intent)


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


def finish_install(root, expected, marker, intent):
    """Reconcile each exact staged/renamed volume after an interrupted install."""
    if intent.is_symlink():
        raise ValueError("Unsafe observability installation intent")
    proof = json.loads(intent.read_text())
    generation = int((root / "fence").read_text()) if (root / "fence").exists() else 0
    if (
        proof.get("snapshotId") != expected["snapshotId"]
        or proof.get("sha256") != expected["sha256"]
        or proof.get("instanceId") != root.name
        or type(proof.get("generation")) is not int
        or proof["generation"] > generation
        or proof.get("phase") != "installing"
        or not isinstance(proof.get("volumes"), dict)
        or set(proof["volumes"]) != set(volume_names(root))
    ):
        raise ValueError("Observability installation proof changed")
    if (
        marker.is_symlink()
        or marker.exists()
        and json.loads(marker.read_text()) != expected
    ):
        raise ValueError("Observability success marker belongs to another installation")
    stage = root / ".site-restore-staging"
    if stage.is_symlink():
        raise ValueError("Unsafe observability staging root")
    # Validate ALL target/staging identities before the first new rename.
    pending = []
    for name, fingerprint in proof["volumes"].items():
        target, staged = root / name, stage / name
        if staged.is_symlink():
            raise ValueError("Unsafe observability staged volume")
        if staged.exists():
            if (
                any(target.iterdir())
                or not staged.is_dir()
                or staged.is_symlink()
                or tree_proof(staged, MAX_BYTES) != fingerprint
            ):
                raise ValueError("Observability target/staging volume drifted")
            persist_tree(staged, MAX_BYTES)
            pending.append((staged, target))
        elif tree_proof(target, MAX_BYTES) == fingerprint:
            persist_tree(target, MAX_BYTES)
        else:
            raise ValueError("Observability target volume drifted")
    for staged, target in pending:
        os.replace(staged, target)
        sync_path(stage, directory=True)
        sync_path(root, directory=True)
    # No success marker can overtake any data or directory fsync.
    sync_path(root, directory=True)
    durable_json(marker, expected)
    if stage.exists():
        stage.rmdir()
        sync_path(root, directory=True)
    return {"restored": True, "unchanged": not pending, "sha256": expected["sha256"]}


def source_containers(runtime, root):
    """Separate post-stop container closure proof; never alter engine footprint."""
    expected = set(json.loads((root / "compose.json").read_text()).get("services", {}))
    ids = (
        runtime.run(
            [
                "docker",
                "ps",
                "-aq",
                "--no-trunc",
                "--filter",
                "label=com.docker.compose.project=pd-" + root.name,
            ]
        )
        .decode()
        .split()
    )
    if (
        not ids
        or len(ids) > 16
        or any(not re.fullmatch(r"[a-f0-9]{12,64}", identity) for identity in ids)
    ):
        raise ValueError("Observability source container proof is unavailable")
    rows = json.loads(runtime.run(["docker", "inspect", *ids]))
    seen, proof = set(), []
    for row in rows:
        labels = row.get("Config", {}).get("Labels", {})
        service = labels.get("com.docker.compose.service")
        state = row.get("State", {})
        if (
            service not in expected
            or service in seen
            or labels.get("com.docker.compose.project") != "pd-" + root.name
            or labels.get("com.docker.compose.project.config_files")
            != str(root / "compose.json")
            or state.get("Running") is not False
            or state.get("Restarting") is not False
            or state.get("Status") not in ("created", "exited")
            or not re.fullmatch(r"[a-f0-9]{64}", row.get("Id", ""))
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", row.get("Image", ""))
        ):
            raise ValueError(
                "Observability source ownership or stopped identity changed"
            )
        seen.add(service)
        proof.append({"id": row["Id"], "image": row["Image"]})
    if seen != expected or len(rows) != len(ids):
        raise ValueError("Observability source container proof is incomplete")
    return {
        "sourceInstanceId": root.name,
        "sourceContainers": sorted(proof, key=lambda value: value["id"]),
    }
