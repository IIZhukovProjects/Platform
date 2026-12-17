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


def require_stopped(runtime, root):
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
        if (state.get("Running") is not False or state.get("Restarting") is not False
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
                    return checked.replace(uid=item.uid, gid=item.gid)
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
