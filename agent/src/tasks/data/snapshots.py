"""Data snapshot export, restore and removal."""

import json
import os
import shutil
import tarfile
import tempfile
from pathlib import Path

from ..validation import safe


def snapshot(runtime, root, action, payload):
    id = safe(payload["snapshotId"])
    kind = payload["kind"]
    folder = root / "snapshots" / id
    archive = runtime.root / "exports" / (id + ".tar.gz")
    archive.parent.mkdir(exist_ok=True, mode=0o700)
    if archive.exists():
        return runtime.export_info(archive, id)
    if folder.exists():
        shutil.rmtree(folder)
    if kind == "postgresql":
        folder.mkdir(parents=True, exist_ok=True)
        runtime.run(
            [
                "docker",
                "exec",
                "--user",
                "0",
                "pd-" + root.name + "-postgres",
                "sh",
                "-c",
                "mkdir -p /snapshots/"
                + id
                + " && chown postgres:postgres /snapshots/"
                + id,
            ]
        )
        runtime.run(
            [
                "docker",
                "exec",
                "--env",
                "PGPASSFILE=/config/pgpass",
                "--user",
                "postgres",
                "pd-" + root.name + "-postgres",
                "pg_basebackup",
                "-h",
                payload.get("address", "127.0.0.1"),
                "-p",
                str(int(payload.get("port", 5432))),
                "-U",
                "postgres",
                "-D",
                "/snapshots/" + id,
                "-Fp",
                "-X",
                "stream",
                "-c",
                "fast",
            ],
            timeout=7200,
        )
    elif kind == "kv":
        folder.mkdir(parents=True, exist_ok=True)
        # admin.conf contains only the env assignment; password never enters argv/receipts.
        runtime.run(
            [
                "docker",
                "exec",
                "pd-" + root.name + "-valkey",
                "sh",
                "-c",
                ". /config/admin.env; export REDISCLI_AUTH; valkey-cli -p "
                + str(int(payload.get("port", 6379)))
                + " --rdb /snapshots/"
                + id
                + "/dump.rdb",
            ],
            timeout=7200,
        )
    else:
        raise ValueError("S3 backups use the native object archive driver")
    fd, tmp = tempfile.mkstemp(dir=archive.parent)
    os.close(fd)
    try:
        with tarfile.open(tmp, "w:gz") as tar:
            tar.add(folder, arcname="data")
        os.chmod(tmp, 0o600)
        os.replace(tmp, archive)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    shutil.rmtree(folder)
    return runtime.export_info(archive, id)


def remove_snapshot(runtime, root, action, payload):
    (runtime.root / "exports" / (safe(payload["snapshotId"]) + ".tar.gz")).unlink(
        missing_ok=True
    )
    return {"removed": True}


def restore(runtime, root, action, payload):
    id = safe(payload["snapshotId"])
    archive = runtime.root / "exports" / (id + ".tar.gz")
    marker = root / "restore.json"
    digest = runtime.export_info(archive, id)["sha256"]
    if marker.exists() and json.loads(marker.read_text()) == {
        "snapshotId": id,
        "sha256": digest,
    }:
        return {"restored": True, "unchanged": True}
    target = root / "data"
    if target.is_symlink():
        raise ValueError("Unsafe restore directory")
    if target.exists() and any(target.iterdir()):
        raise ValueError("Restore requires empty new data volume")
    target.mkdir(exist_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            if (
                not member.name.startswith("data/")
                or member.issym()
                or member.islnk()
                or member.isdev()
            ):
                if member.name == "data":
                    continue
                raise ValueError("Unsafe archive entry")
            relative = Path(member.name).relative_to("data")
            if ".." in relative.parts:
                raise ValueError("Unsafe archive path")
            destination = target / relative
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True, mode=0o700)
            elif member.isfile():
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                source = tar.extractfile(member)
                with source, open(destination, "wb") as out:
                    os.chmod(destination, 0o600)
                    shutil.copyfileobj(source, out)
            else:
                raise ValueError("Unsupported archive entry")
    runtime.run(["chown", "-R", "999:999", str(target)])
    runtime.write(marker, json.dumps({"snapshotId": id, "sha256": digest}))
    return {"restored": True}
