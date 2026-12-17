"""Opaque authenticated backup chunks on selected VPS; no decryption key lives here."""

import base64
import fcntl
import hashlib
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..validation import safe


class Chunk(BaseModel):
    contentBase64: str = Field(max_length=6000000)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class Manifest(BaseModel):
    chunks: list[dict] = Field(max_length=1000000)


class BackupStorage:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def durable_parents(self, path):
        boundary = self.root.parent
        current = Path(path)
        while True:
            fd = os.open(current, os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            if current == boundary:
                break
            if boundary not in current.parents:
                raise ValueError("Backup path exceeds storage boundary")
            current = current.parent

    def path(self, target, backup):
        return self.root / safe(target) / safe(backup)

    @contextmanager
    def locked(self, target, backup):
        locks = self.root / "locks"
        locks.mkdir(exist_ok=True, mode=0o700)
        identity = hashlib.sha256(
            (safe(target) + ":" + safe(backup)).encode()
        ).hexdigest()
        with open(locks / identity, "a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield

    def put(self, target, backup, index, body):
        with self.locked(target, backup):
            return self._put(target, backup, index, body)

    def _put(self, target, backup, index, body):
        path = self.path(target, backup)
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            payload = base64.b64decode(body.contentBase64, validate=True)
        except ValueError:
            raise HTTPException(422, "Invalid base64 chunk") from None
        if (
            len(payload) > 4 * 1024 * 1024 + 64
            or hashlib.sha256(payload).hexdigest() != body.sha256
        ):
            raise HTTPException(422, "Chunk checksum mismatch")
        destination = path / str(index)
        if (path / "manifest.json").exists():
            if (
                destination.is_file()
                and hashlib.sha256(destination.read_bytes()).hexdigest() == body.sha256
            ):
                with destination.open("rb") as stream:
                    os.fsync(stream.fileno())
                self.durable_parents(path)
                return {"sha256": body.sha256, "published": True}
            raise HTTPException(409, "Published artifacts are immutable")
        if destination.exists():
            if hashlib.sha256(destination.read_bytes()).hexdigest() != body.sha256:
                raise HTTPException(409, "Chunk index has another payload")
            with destination.open("rb") as stream:
                os.fsync(stream.fileno())
            self.durable_parents(path)
            return {"sha256": body.sha256}
        fd, tmp = tempfile.mkstemp(dir=path)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, destination)
            self.durable_parents(path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return {"sha256": body.sha256}

    def publish(self, target, backup, manifest):
        with self.locked(target, backup):
            return self._publish(target, backup, manifest)

    def _publish(self, target, backup, manifest):
        root = self.path(target, backup)
        if not manifest.chunks:
            raise HTTPException(422, "Empty backup manifest")
        for i, entry in enumerate(manifest.chunks):
            file = root / str(i)
            if (
                entry.get("index") != i
                or not file.is_file()
                or file.stat().st_size != entry.get("size")
                or hashlib.sha256(file.read_bytes()).hexdigest() != entry.get("sha256")
            ):
                raise HTTPException(409, "Incomplete or corrupted artifact")
        data = json.dumps(manifest.model_dump(), sort_keys=True)
        final = root / "manifest.json"
        if final.exists() and final.read_text() != data:
            raise HTTPException(409, "Artifact has another manifest")
        temp = root / "manifest.tmp"
        temp.write_text(data)
        os.chmod(temp, 0o600)
        with open(temp, "rb") as stream:
            os.fsync(stream.fileno())
        os.replace(temp, final)
        fd = os.open(root, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        self.durable_parents(root)
        return {"verified": True, "chunks": len(manifest.chunks)}


def install_backup_routes(app, auth, runtime):
    storage = BackupStorage(runtime.root / "backups")
    router = APIRouter(prefix="/v1/data", dependencies=[Depends(auth)])

    @router.get("/artifacts/{target}")
    def repository_inventory(target: str):
        root = storage.root / safe(target)
        if root.is_symlink():
            raise HTTPException(409, "Unsafe backup repository")
        if not root.exists():
            return {"version": 1, "artifacts": [], "incomplete": []}
        published, incomplete, size = [], [], 0
        for directory in sorted(root.iterdir()):
            if len(published) + len(incomplete) >= 1024 or not directory.is_dir() or directory.is_symlink():
                raise HTTPException(409, "Unsupported backup repository layout or object count")
            safe(directory.name)
            manifest = directory / "manifest.json"
            if not manifest.is_file():
                incomplete.append(directory.name)
                continue
            if manifest.is_symlink() or manifest.stat().st_size > 4 * 1024**2:
                raise HTTPException(409, "Invalid backup repository manifest")
            raw = manifest.read_bytes()
            size += len(raw)
            if size > 8 * 1024**2:
                raise HTTPException(409, "Backup repository metadata exceeds migration limit")
            try:
                chunks = Manifest.model_validate_json(raw).chunks
                if not chunks or any(entry.get("index") != index or type(entry.get("size")) is not int
                    or not 0 < entry["size"] <= 4 * 1024**2 + 64
                    or not isinstance(entry.get("sha256"), str) or len(entry["sha256"]) != 64
                    for index, entry in enumerate(chunks)):
                    raise ValueError("Invalid chunks")
            except (ValueError, KeyError, TypeError):
                raise HTTPException(409, "Invalid backup repository manifest") from None
            published.append({"storageId": directory.name, "chunks": chunks})
        return {"version": 1, "artifacts": published, "incomplete": incomplete}

    @router.put("/artifacts/{target}/{backup}/chunks/{index}")
    def upload(target: str, backup: str, index: int, body: Chunk):
        if index < 0 or index >= 1000000:
            raise HTTPException(422, "Invalid chunk index")
        return storage.put(target, backup, index, body)

    @router.post("/artifacts/{target}/{backup}/publish")
    def publish(target: str, backup: str, body: Manifest):
        return storage.publish(target, backup, body)

    @router.get("/artifacts/{target}/{backup}/chunks/{index}")
    def download(target: str, backup: str, index: int):
        root = storage.path(target, backup)
        if (
            index < 0
            or not (root / "manifest.json").is_file()
            or not (root / str(index)).is_file()
        ):
            raise HTTPException(404, "Artifact chunk not found")
        return FileResponse(root / str(index), media_type="application/octet-stream")

    @router.delete("/artifacts/{target}/{backup}")
    def remove(target: str, backup: str):
        root = storage.path(target, backup)
        if root.exists():
            shutil.rmtree(root)
        return {"removed": True}

    @router.put("/restore-inputs/{backup}/chunks/{index}")
    def restore_chunk(backup: str, index: int, body: Chunk):
        if index < 0 or index >= 1000000:
            raise HTTPException(422, "Invalid chunk index")
        return storage.put("restore", backup, index, body)

    @router.post("/restore-inputs/{backup}/publish")
    def restore_publish(backup: str, body: Manifest):
        storage.publish("restore", backup, body)
        root = storage.path("restore", backup)
        dest = runtime.root / "exports" / (safe(backup) + ".tar.gz")
        dest.parent.mkdir(exist_ok=True, mode=0o700)
        temp = dest.with_suffix(".tmp")
        with open(temp, "wb") as stream:
            os.chmod(temp, 0o600)
            for entry in body.chunks:
                with open(root / str(entry["index"]), "rb") as source:
                    shutil.copyfileobj(source, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, dest)
        for directory in (dest.parent, runtime.root):
            fd = os.open(directory, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        shutil.rmtree(root)
        return {"ready": True}

    app.include_router(router)
    return storage
