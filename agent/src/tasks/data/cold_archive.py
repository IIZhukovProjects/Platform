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
from pathlib import PurePosixPath

from ..validation import safe


def require_stopped(runtime, root, *, stopped=True):
    identities = runtime.run([
        "docker", "ps", "-aq", "--filter",
        "label=platform.data.instance=" + root.name,
    ]).decode().split()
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
        if stopped and (state.get("Running") is not False or state.get("Restarting") is not False
                or state.get("Status") not in ("exited", "created")):
            raise ValueError("Cold archive requires stopped containers")
    return sorted(container["Image"] for container in containers)


def export_volume(runtime, root, snapshot_id):
    snapshot_id = safe(snapshot_id)
    images = require_stopped(runtime, root)
    volume = root / "data"
    if volume.is_symlink() or not volume.is_dir():
        raise ValueError("Invalid source volume")
    archive = runtime.root / "exports" / (snapshot_id + ".tar.gz")
    archive.parent.mkdir(mode=0o700, exist_ok=True)
    if archive.exists():
        raise ValueError("Cold archive identity already exists; reconcile receipt")
    for entry in volume.rglob("*"):
        if entry.is_symlink() or not (entry.is_dir() or entry.is_file()):
            raise ValueError("Unsupported volume entry")
    descriptor, temporary = tempfile.mkstemp(dir=archive.parent)
    os.close(descriptor)
    try:
        with tarfile.open(temporary, "w:gz") as output:
            output.add(volume, arcname="data", recursive=True)
        if images != require_stopped(runtime, root):
            raise ValueError("Source image identity changed during archive")
        os.chmod(temporary, 0o600)
        os.replace(temporary, archive)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return {**runtime.export_info(archive, snapshot_id), "images": images,
            "format": "cold-data-volume-v1"}


def import_volume(root, archive, expected_sha256, *, max_bytes):
    """Verify and stage into a new empty volume; never overwrite existing data."""
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("An explicit positive expanded size limit is required")
    with open(archive, "rb") as source:
        actual = hashlib.file_digest(source, "sha256").hexdigest()
    if actual != expected_sha256:
        raise ValueError("Cold archive checksum mismatch")
    target = root / "data"
    if target.is_symlink() or (target.exists() and any(target.iterdir())):
        raise ValueError("Destination volume must be empty")
    stage = root / ".cold-import"
    if stage.exists() or stage.is_symlink():
        raise ValueError("Unreconciled cold import staging directory")
    stage.mkdir(mode=0o700)
    try:
        total = 0
        names = set()
        with tarfile.open(archive, "r:gz") as source:
            for member in source:
                path = PurePosixPath(member.name)
                if (path.is_absolute() or ".." in path.parts or not path.parts
                        or path.parts[0] != "data" or member.name in names
                        or not (member.isdir() or member.isfile())
                        or member.size < 0):
                    raise ValueError("Unsafe cold archive entry")
                names.add(member.name)
                total += member.size
                if total > max_bytes:
                    raise ValueError("Cold archive exceeds destination reservation")
                def preserve_owner(item, destination):
                    checked = tarfile.data_filter(item, destination)
                    if checked is None:
                        raise ValueError("Unsafe archive entry")
                    return checked.replace(uid=item.uid, gid=item.gid, mode=item.mode & 0o777)
                source.extract(member, stage, filter=preserve_owner)
        restored = stage / "data"
        if not restored.is_dir():
            raise ValueError("Cold archive has no volume")
        if target.exists():
            target.rmdir()
        os.replace(restored, target)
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
        return {"stopped": True, "images": require_stopped(runtime, root)}
    snapshot_id = safe(payload["snapshotId"])
    if action == "cold-volume-export":
        expected = payload["expectedImages"]
        if not isinstance(expected, list) or not expected:
            raise ValueError("Pinned image proof is required")
        if require_stopped(runtime, root) != sorted(expected):
            raise ValueError("Source image proof changed")
        return export_volume(runtime, root, snapshot_id)
    if action != "cold-volume-import":
        raise ValueError("Unsupported cold volume action")
    expected = payload["expectedImages"]
    if not isinstance(expected, list) or not expected:
        raise ValueError("Pinned image proof is required")
    installed = runtime.run([
        "docker", "ps", "-aq", "--filter",
        "label=platform.data.instance=" + root.name,
    ]).decode().split()
    if installed or (root / "compose.json").exists():
        raise ValueError("Cold import requires an uninstalled destination")
    archive = runtime.root / "exports" / (snapshot_id + ".tar.gz")
    marker = root / "cold-import.json"
    digest = payload["sha256"]
    receipt = {"snapshotId": snapshot_id, "sha256": digest, "images": sorted(expected)}
    if marker.is_file():
        if json.loads(marker.read_text()) == receipt:
            return {"restored": True, "unchanged": True, "sha256": digest}
        raise ValueError("Destination already belongs to another cold import")
    result = import_volume(root, archive, digest, max_bytes=payload["maxBytes"])
    runtime.write(marker, json.dumps(receipt))
    return result
