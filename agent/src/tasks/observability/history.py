"""Quiesced archives of the local observability backends."""

import hashlib
import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
import time
from contextlib import ExitStack, closing
from pathlib import Path, PurePosixPath

from .journal import journal_files, locked_journals

SERVICES = ("prometheus", "loki", "tempo", "mimir")
MAX_BYTES = 16 * 1024**3
MAX_MEMBERS = 100_000
MANIFEST = "history.json"


def compatibility(root):
    config = json.loads((root / "compose.json").read_text())["services"]
    hashes = {}
    for service in SERVICES:
        volume = f"./volume-{service}:"
        if not any(mount.startswith(volume) for mount in config[service]["volumes"]):
            raise ValueError("Unsupported observability volume layout")
        data = (root / f"{service}.json").read_bytes()
        hashes[service] = {
            "image": config[service]["image"],
            "config": hashlib.sha256(data).hexdigest(),
        }
    return {"format": 1, "backends": hashes}


def storage_paths(root):
    paths = [root / f"volume-{service}" for service in SERVICES]
    if any(path.is_symlink() or not path.is_dir() for path in paths):
        raise ValueError("Observability volumes are missing or unsafe")
    return paths


def write_archive(root, archive, manifest):
    paths = storage_paths(root)
    size = count = 0

    def include(entry):
        nonlocal size, count
        size += entry.size
        count += 1
        if (
            not (entry.isfile() or entry.isdir())
            or size > MAX_BYTES
            or count >= MAX_MEMBERS
        ):
            raise ValueError("Unsupported or oversized observability volume")
        return entry

    with tempfile.TemporaryDirectory(dir=archive.parent) as directory:
        stage = Path(directory)
        info = stage / MANIFEST
        info.write_text(json.dumps(manifest, sort_keys=True))
        temporary = stage / "history.tar.gz"
        with tarfile.open(temporary, "w:gz", compresslevel=1) as output:
            output.add(info, arcname=MANIFEST)
            for path in paths:
                output.add(path, arcname=path.name, filter=include)
        temporary.chmod(0o600)
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, archive)


def start_stack(root, compose):
    # Compose supports readiness waiting on `up`, not on `start`.
    # Keep container identities and bind-mount configuration unchanged.
    compose(root, "up", "--detach", "--no-recreate", "--wait", "--wait-timeout", "180")


def snapshot_history(root, archive, compose):
    manifest = compatibility(root)
    journal_files(root)
    try:
        compose(root, "stop", "--timeout", "60", *SERVICES, "readiness")
        if not archive.exists():
            write_archive(root, archive, manifest)
    finally:
        start_stack(root, compose)


def extract(archive, stage, expected):
    allowed = {f"volume-{service}" for service in SERVICES}
    with tarfile.open(archive, "r|gz") as source:
        manifest = source.next()
        if (
            not manifest
            or manifest.name != MANIFEST
            or not manifest.isfile()
            or manifest.size > 4096
        ):
            raise ValueError("Invalid observability archive manifest")
        with source.extractfile(manifest) as reader:
            if json.load(reader) != expected:
                raise ValueError("Observability storage versions or config differ")
        total = 0
        for index, member in enumerate(iter(source.next, None)):
            path = PurePosixPath(member.name)
            total += member.size
            if (
                not path.parts
                or path.parts[0] not in allowed
                or ".." in path.parts
                or total > MAX_BYTES
                or index >= MAX_MEMBERS
            ):
                raise ValueError("Unsafe observability archive entry")
            target = stage.joinpath(*path.parts)
            if member.isdir():
                target.mkdir(mode=0o700)
            elif member.isfile():
                with source.extractfile(member) as reader, target.open("xb") as output:
                    shutil.copyfileobj(reader, output, 1024 * 1024)
                target.chmod(0o600)
            else:
                raise ValueError("Unsupported observability archive entry")
            os.chown(target, 999, 999)
    storage_paths(stage)


def restore_history(root, archive, snapshot_id, captured_at, compose):
    paths = storage_paths(root)
    journals = journal_files(root)
    previous = root / ("history-previous-" + snapshot_id)
    with tempfile.TemporaryDirectory(dir=root) as directory:
        stage = Path(directory)
        extract(archive, stage, compatibility(root))
        previous.mkdir(mode=0o700)
        try:
            compose(root, "stop", "--timeout", "60", *SERVICES, "otlp", "readiness")
            with locked_journals(root, exclusive=True), ExitStack() as stack:
                if journals != journal_files(root):
                    raise ValueError("Journal layout changed during history restore")
                for path in paths:
                    path.rename(previous / path.name)
                    (stage / path.name).rename(path)
                for journal in journals:
                    uri = journal.absolute().as_uri() + "?mode=rw"
                    db = stack.enter_context(
                        closing(sqlite3.connect(uri, timeout=30, uri=True))
                    )
                    stack.enter_context(db)
                    db.execute(
                        """UPDATE receipts SET delivered_at=NULL, due_at=?, attempts=0
                           WHERE delivered_at >= ?""",
                        (time.time(), captured_at),
                    )
            start_stack(root, compose)
        except (OSError, RuntimeError, sqlite3.Error, ValueError):
            if any(previous.iterdir()):
                compose(root, "stop", "--timeout", "60", *SERVICES, "otlp", "readiness")
                for path in paths:
                    saved = previous / path.name
                    if saved.is_dir():
                        if path.is_dir():
                            path.rename(stage / path.name)
                        saved.rename(path)
            start_stack(root, compose)
            raise
    return {"restored": True, "previousVolumes": previous.name}
