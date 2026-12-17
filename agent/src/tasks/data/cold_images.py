"""Preserve engine layers and validate immutable image IDs before any startup."""

import json
import os
import re
import shutil

from ..validation import safe
from .cold_archive import durable_json, require_stopped, sync_path


def perform(runtime, root, action, payload):
    snapshot = safe(payload["snapshotId"])
    images = payload["expectedImages"]
    if (
        not isinstance(images, list)
        or not images
        or len(images) > 16
        or any(not re.fullmatch(r"sha256:[a-f0-9]{64}", image) for image in images)
    ):
        raise ValueError("Invalid immutable engine image identities")
    limit = payload["maxBytes"]
    if type(limit) is not int or limit <= 0:
        raise ValueError("Explicit engine staging bound required")
    archive = runtime.root / "exports" / (snapshot + ".tar.gz")
    archive.parent.mkdir(mode=0o700, exist_ok=True)
    if action == "cold-image-export":
        if require_stopped(runtime, root) != sorted(images):
            raise ValueError("Source image proof changed")
        intent = archive.with_suffix(".intent.json")
        if archive.exists():
            if intent.is_file() and json.loads(
                intent.read_text()
            ) == runtime.export_info(archive, snapshot):
                sync_path(archive)
                sync_path(archive.parent, directory=True)
                return runtime.export_info(archive, snapshot)
            raise ValueError("Unreconciled engine archive")
        inspected = json.loads(
            runtime.run(["docker", "image", "inspect", *sorted(set(images))])
        )
        required = sum(item["Size"] for item in inspected) + 16 * 1024**2
        if required > limit or shutil.disk_usage(archive.parent).free < required:
            raise ValueError("Insufficient reserved engine staging space")
        temporary = archive.with_suffix(".partial")
        if temporary.exists():
            temporary.unlink()
        runtime.run(
            [
                "docker",
                "image",
                "save",
                "--output",
                str(temporary),
                *sorted(set(images)),
            ],
            timeout=7200,
        )
        os.chmod(temporary, 0o600)
        if temporary.stat().st_size > limit:
            temporary.unlink()
            raise ValueError("Engine archive exceeds reservation")
        sync_path(temporary)
        durable_json(intent, runtime.export_info(temporary, snapshot))
        os.replace(temporary, archive)
        sync_path(archive.parent, directory=True)
        return runtime.export_info(archive, snapshot)
    if action != "cold-image-import":
        raise ValueError("Unsupported engine archive action")
    actual = runtime.export_info(archive, snapshot)
    if actual["sha256"] != payload["sha256"] or actual["size"] > limit:
        raise ValueError("Engine archive checksum or reservation mismatch")
    # Docker's loader receives only a checksum-verified archive from our stopped
    # source. No image tag is used to select the engine to start.
    if shutil.disk_usage(archive.parent).free < limit * 2:
        raise ValueError("Insufficient reserved Docker image import space")
    runtime.run(["docker", "image", "load", "--input", str(archive)], timeout=7200)
    inspected = json.loads(
        runtime.run(["docker", "image", "inspect", *sorted(set(images))])
    )
    if sorted(row["Id"] for row in inspected) != sorted(set(images)):
        raise ValueError("Loaded engine image identities differ")
    return {"loaded": True, "images": sorted(images)}
