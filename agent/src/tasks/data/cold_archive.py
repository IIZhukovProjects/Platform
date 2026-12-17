"""Offline single-node volume archive primitives for a fenced migration coordinator.

These helpers do not stop/start services, change catalog identity or grant cutover
permission. The caller must retain its exclusive instance fence throughout.
"""

import hashlib
import json
import os
import shutil
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath

from ..validation import safe


def require_stopped(runtime, root, *, stopped=True):
    identities = (
        runtime.run(
            [
                "docker",
                "ps",
                "-aq",
                "--filter",
                "label=platform.data.instance=" + root.name,
            ]
        )
        .decode()
        .split()
    )
    if not identities:
        raise ValueError("An installed stopped instance is required")
    import re

    if any(not re.fullmatch(r"[a-f0-9]{12,64}", item) for item in identities):
        raise ValueError("Invalid container identity")
    containers = json.loads(runtime.run(["docker", "inspect", *identities]))
    if len(containers) != len(identities):
        raise ValueError("Incomplete stopped instance proof")
    for container in containers:
        state = container.get("State", {})
        if stopped and (
            state.get("Running") is not False
            or state.get("Restarting") is not False
            or state.get("Status") not in ("exited", "created")
        ):
            raise ValueError("Cold archive requires stopped containers")
    return sorted(container["Image"] for container in containers)


def export_volume(runtime, root, snapshot_id, *, max_bytes):
    snapshot_id = safe(snapshot_id)
    images = require_stopped(runtime, root)
    volume = root / "data"
    if volume.is_symlink() or not volume.is_dir():
        raise ValueError("Invalid source volume")
    archive = runtime.root / "exports" / (snapshot_id + ".tar.gz")
    archive.parent.mkdir(mode=0o700, exist_ok=True)
    intent = archive.with_suffix(".intent.json")
    if archive.exists():
        if intent.is_file():
            proof = json.loads(intent.read_text())
            if (
                proof.get("images") == images
                and runtime.export_info(archive, snapshot_id) == proof["archive"]
            ):
                sync_path(archive)
                sync_path(archive.parent, directory=True)
                return {
                    **proof["archive"],
                    "images": images,
                    "format": "cold-data-volume-v1",
                }
        raise ValueError("Cold archive identity requires reconciliation")
    if (
        type(max_bytes) is not int
        or max_bytes <= 0
        or shutil.disk_usage(archive.parent).free < max_bytes
    ):
        raise ValueError("Insufficient reserved cold archive staging space")
    started, expanded = time.monotonic(), 0
    for index, entry in enumerate(volume.rglob("*")):
        if (
            index > 100000
            or len(str(entry.relative_to(volume))) > 1024
            or time.monotonic() - started > 7200
        ):
            raise ValueError("Cold volume traversal limit exceeded")
        if entry.is_file():
            expanded += entry.stat().st_size
            if expanded > max_bytes:
                raise ValueError("Cold source exceeds staging reservation")
        if entry.is_symlink() or not (entry.is_dir() or entry.is_file()):
            raise ValueError("Unsupported volume entry")
    descriptor, temporary = tempfile.mkstemp(dir=archive.parent)
    os.close(descriptor)
    try:
        with open(temporary, "wb") as stream:
            bounded = BoundedOutput(stream, max_bytes, time.monotonic() + 7200)
            with tarfile.open(fileobj=bounded, mode="w:gz") as output:
                output.add(volume, arcname="data", recursive=True)
        if images != require_stopped(runtime, root):
            raise ValueError("Source image identity changed during archive")
        os.chmod(temporary, 0o600)
        sync_path(Path(temporary))
        durable_json(
            intent,
            {
                "images": images,
                "archive": runtime.export_info(Path(temporary), snapshot_id),
            },
        )
        os.replace(temporary, archive)
        sync_path(archive.parent, directory=True)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return {
        **runtime.export_info(archive, snapshot_id),
        "images": images,
        "format": "cold-data-volume-v1",
    }


def import_volume(root, archive, expected_sha256, *, max_bytes):
    """Verify and stage into a new empty volume; never overwrite existing data."""
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("An explicit positive expanded size limit is required")
    with open(archive, "rb") as source:
        actual = hashlib.file_digest(source, "sha256").hexdigest()
    if actual != expected_sha256:
        raise ValueError("Cold archive checksum mismatch")
    target = root / "data"
    intent = root / "cold-volume-intent.json"
    if intent.is_file() and target.is_dir() and not target.is_symlink():
        proof = json.loads(intent.read_text())
        if proof.get("sha256") == actual and proof.get("tree") == tree_proof(
            target, max_bytes
        ):
            persist_tree(target, max_bytes)
            sync_path(root, directory=True)
            return {
                "restored": True,
                "unchanged": True,
                "sha256": actual,
                "expandedBytes": proof["bytes"],
            }
    if target.is_symlink() or (target.exists() and any(target.iterdir())):
        raise ValueError("Destination volume must be empty")
    stage = root / ".cold-import"
    if stage.exists() or stage.is_symlink():
        raise ValueError("Unreconciled cold import staging directory")
    if shutil.disk_usage(root).free < max_bytes:
        raise ValueError("Insufficient reserved cold import space")
    stage.mkdir(mode=0o700)
    try:
        total = 0
        names = set()
        started = time.monotonic()
        with tarfile.open(archive, "r:gz") as source:
            for index, member in enumerate(source):
                if (
                    index > 100000
                    or len(member.name) > 1024
                    or time.monotonic() - started > 7200
                ):
                    raise ValueError("Cold archive processing limit exceeded")
                path = PurePosixPath(member.name)
                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or not path.parts
                    or path.parts[0] != "data"
                    or member.name in names
                    or not (member.isdir() or member.isfile())
                    or member.size < 0
                ):
                    raise ValueError("Unsafe cold archive entry")
                names.add(member.name)
                total += member.size
                if total > max_bytes:
                    raise ValueError("Cold archive exceeds destination reservation")

                def preserve_owner(item, destination):
                    checked = tarfile.data_filter(item, destination)
                    if checked is None:
                        raise ValueError("Unsafe archive entry")
                    return checked.replace(
                        uid=item.uid, gid=item.gid, mode=item.mode & 0o777
                    )

                source.extract(member, stage, filter=preserve_owner)
        restored = stage / "data"
        if not restored.is_dir():
            raise ValueError("Cold archive has no volume")
        proof = {
            "sha256": actual,
            "tree": tree_proof(restored, max_bytes),
            "bytes": total,
        }
        persist_tree(restored, max_bytes)
        sync_path(stage, directory=True)
        durable_json(intent, proof)
        if target.exists():
            target.rmdir()
        os.replace(restored, target)
        sync_path(stage, directory=True)
        sync_path(root, directory=True)
    finally:
        shutil.rmtree(stage)
    return {"restored": True, "sha256": actual, "expandedBytes": total}


def perform(runtime, root, action, payload):
    """Typed tasks under DataRuntime's existing instance fence/receipt lock.

    Source exports are deliberately retained. Import never starts the target.
    Caller imports into an uninstalled destination then applies the same pinned bundle.
    """
    if action == "cold-volume-images":
        return {"images": require_stopped(runtime, root, stopped=False)}
    if action == "cold-volume-status":
        images = require_stopped(runtime, root)
        ids = (
            runtime.run(
                [
                    "docker",
                    "ps",
                    "-aq",
                    "--filter",
                    "label=platform.data.instance=" + root.name,
                ]
            )
            .decode()
            .split()
        )
        rows = json.loads(runtime.run(["docker", "inspect", *ids]))
        services = {
            row["Config"]["Labels"]["com.docker.compose.service"]: row["Image"]
            for row in rows
        }
        if len(services) != len(rows):
            raise ValueError("Duplicate source service identity")
        return {
            "stopped": True,
            "images": images,
            "serviceImages": services,
            "containers": [{"id": row["Id"], "image": row["Image"]} for row in rows],
        }
    snapshot_id = safe(payload["snapshotId"])
    if action == "cold-volume-export":
        expected = payload["expectedImages"]
        if not isinstance(expected, list) or not expected:
            raise ValueError("Pinned image proof is required")
        if require_stopped(runtime, root) != sorted(expected):
            raise ValueError("Source image proof changed")
        return export_volume(runtime, root, snapshot_id, max_bytes=payload["maxBytes"])
    if action != "cold-volume-import":
        raise ValueError("Unsupported cold volume action")
    expected = payload["expectedImages"]
    if not isinstance(expected, list) or not expected:
        raise ValueError("Pinned image proof is required")
    installed = (
        runtime.run(
            [
                "docker",
                "ps",
                "-aq",
                "--filter",
                "label=platform.data.instance=" + root.name,
            ]
        )
        .decode()
        .split()
    )
    if installed or (root / "compose.json").exists():
        raise ValueError("Cold import requires an uninstalled destination")
    archive = runtime.root / "exports" / (snapshot_id + ".tar.gz")
    marker = root / "cold-import.json"
    digest = payload["sha256"]
    receipt = {"snapshotId": snapshot_id, "sha256": digest, "images": sorted(expected)}
    if marker.is_file():
        if json.loads(marker.read_text()) == receipt:
            verify_import_receipt(root, digest, payload["maxBytes"])
            inspected = json.loads(
                runtime.run(["docker", "image", "inspect", *sorted(set(expected))])
            )
            if sorted(row["Id"] for row in inspected) != sorted(set(expected)):
                raise ValueError("Imported engine image proof changed")
            return {"restored": True, "unchanged": True, "sha256": digest}
        raise ValueError("Destination already belongs to another cold import")
    result = import_volume(root, archive, digest, max_bytes=payload["maxBytes"])
    durable_json(marker, receipt)
    return result


def tree_proof(root, max_bytes):
    digest = hashlib.sha256()
    stat = root.stat()
    digest.update(
        json.dumps([".", stat.st_uid, stat.st_gid, stat.st_mode & 0o777]).encode()
    )
    total = 0
    started = time.monotonic()
    paths = []
    for path in root.rglob("*"):
        if len(paths) >= 100000 or len(str(path.relative_to(root))) > 1024:
            raise ValueError("Cold volume verification limit exceeded")
        paths.append(path)
    for index, path in enumerate(sorted(paths)):
        if index > 100000 or time.monotonic() - started > 7200:
            raise ValueError("Cold volume verification limit exceeded")
        relative = str(path.relative_to(root))
        if (
            len(relative) > 1024
            or path.is_symlink()
            or not (path.is_dir() or path.is_file())
        ):
            raise ValueError("Unsafe restored volume")
        stat = path.stat()
        digest.update(
            json.dumps(
                [
                    relative,
                    stat.st_uid,
                    stat.st_gid,
                    stat.st_mode & 0o777,
                    stat.st_size if path.is_file() else None,
                ]
            ).encode()
        )
        if path.is_file():
            total += stat.st_size
            if total > max_bytes:
                raise ValueError("Cold volume exceeds reservation")
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


class BoundedOutput:
    """Keep compression inside the approved staging/time budget."""

    def __init__(self, stream, limit, deadline):
        self.stream, self.limit, self.deadline = stream, limit, deadline
        self.count = 0

    def write(self, data):
        self.count += len(data)
        if self.count > self.limit or time.monotonic() > self.deadline:
            raise ValueError("Cold archive output budget exceeded")
        return self.stream.write(data)

    def flush(self):
        return self.stream.flush()

    def tell(self):
        return self.stream.tell()


def footprint(runtime, root):
    """Bounded metadata-only sizing while source may still be serving."""
    images = require_stopped(runtime, root, stopped=False)
    metadata = json.loads(
        runtime.run(["docker", "image", "inspect", *sorted(set(images))])
    )
    image_bytes = sum(row["Size"] for row in metadata)
    data_bytes, entries, padded, started = 0, 0, 0, time.monotonic()
    volume = root / "data"
    if volume.is_symlink() or not volume.is_dir():
        raise ValueError("Invalid source volume")
    for path in volume.rglob("*"):
        entries += 1
        if (
            entries > 100000
            or len(str(path.relative_to(volume))) > 1024
            or time.monotonic() - started > 60
        ):
            raise ValueError("Cold footprint processing limit exceeded")
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("Unsupported source volume entry")
        if path.is_file():
            size = path.stat().st_size
            data_bytes += size
            padded += ((size + 511) // 512) * 512
    archive_bound = padded + (entries + 1) * 4096 + 1024**2
    archive_bound += archive_bound // 100 + 1024**2
    image_bound = image_bytes + 16 * 1024**2
    return {
        "dataBytes": data_bytes,
        "entries": entries,
        "images": images,
        "imageBytes": image_bytes,
        "volumeArchiveMaxBytes": archive_bound,
        "imageArchiveMaxBytes": image_bound,
        "sourceStagingMaxBytes": archive_bound + image_bound,
        "sourceFreeBytes": shutil.disk_usage(runtime.root).free,
        "targetStagingMaxBytes": archive_bound * 2
        + image_bound * 2
        + image_bytes
        + data_bytes,
    }


def sync_path(path, *, directory=False):
    """Persist data/metadata without following a swapped symlink."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if directory:
        flags |= os.O_DIRECTORY
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def durable_json(path, value):
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_path(path.parent, directory=True)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def persist_tree(root, max_bytes, *, check=lambda: None):
    """Bound every fsync phase, retaining source when persistence cannot finish."""
    deadline = time.monotonic() + 7200
    directories, total, count = [root], 0, 0

    def guard():
        check()
        if time.monotonic() > deadline:
            raise ValueError("Cold volume persistence deadline exceeded")

    for path in root.rglob("*"):
        guard()
        count += 1
        if (
            count > 100000
            or len(str(path.relative_to(root))) > 1024
            or path.is_symlink()
        ):
            raise ValueError("Cold volume persistence limit exceeded")
        if path.is_file():
            total += path.stat().st_size
            if total > max_bytes:
                raise ValueError("Cold volume exceeds persistence reservation")
            guard()
            sync_path(path)
        elif path.is_dir():
            directories.append(path)
        else:
            raise ValueError("Unsupported cold volume entry")
    for path in sorted(directories, key=lambda value: len(value.parts), reverse=True):
        guard()
        sync_path(path, directory=True)


def verify_import_receipt(root, digest, max_bytes):
    target = root / "data"
    intent = root / "cold-volume-intent.json"
    if (
        target.is_symlink()
        or not target.is_dir()
        or intent.is_symlink()
        or not intent.is_file()
    ):
        raise ValueError("Imported volume persistence proof is missing")
    proof = json.loads(intent.read_text())
    if proof.get("sha256") != digest or proof.get("tree") != tree_proof(
        target, max_bytes
    ):
        raise ValueError("Imported volume persistence proof changed")
    persist_tree(target, max_bytes)
    sync_path(root, directory=True)
