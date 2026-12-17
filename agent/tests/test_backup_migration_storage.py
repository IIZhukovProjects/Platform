"""Durable immutable backup publication used by cross-VPS repository migration."""

import base64
import hashlib
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from agent.src.tasks.data.backups import (
    BackupStorage,
    Chunk,
    Manifest,
    install_backup_routes,
)


def chunk(value):
    return Chunk(
        contentBase64=base64.b64encode(value).decode(),
        sha256=hashlib.sha256(value).hexdigest(),
    )


def test_interrupted_copy_reopens_and_keeps_source_and_published_chunks_immutable(
    tmp_path,
):
    source = BackupStorage(tmp_path / "source")
    destination = BackupStorage(tmp_path / "destination")
    data = [b"opaque encrypted block one", b"opaque encrypted block two"]
    manifest = Manifest(
        chunks=[
            {"index": i, "size": len(block), "sha256": chunk(block).sha256}
            for i, block in enumerate(data)
        ]
    )
    for i, block in enumerate(data):
        source.put("repo", "artifact", i, chunk(block))
    source.publish("repo", "artifact", manifest)
    destination.put("repo", "artifact", 0, chunk(data[0]))
    destination = BackupStorage(destination.root)
    for i, block in enumerate(data):
        destination.put("repo", "artifact", i, chunk(block))
    assert destination.publish("repo", "artifact", manifest)["verified"]
    assert destination.put("repo", "artifact", 0, chunk(data[0]))["published"]
    with pytest.raises(HTTPException) as error:
        destination.put("repo", "artifact", 0, chunk(b"foreign data"))
    assert error.value.status_code == 409
    for i, block in enumerate(data):
        assert source.path("repo", "artifact").joinpath(str(i)).read_bytes() == block
        assert (
            destination.path("repo", "artifact").joinpath(str(i)).read_bytes() == block
        )


def test_repository_inventory_reports_unindexed_published_and_incomplete_artifacts(
    tmp_path,
):
    app = FastAPI()
    runtime = SimpleNamespace(root=tmp_path)
    install_backup_routes(app, lambda: None, runtime)
    storage = BackupStorage(tmp_path / "backups")
    payload = b"encrypted archival bytes"
    storage.put("repo", "unindexed", 0, chunk(payload))
    storage.publish(
        "repo",
        "unindexed",
        Manifest(
            chunks=[{"index": 0, "size": len(payload), "sha256": chunk(payload).sha256}]
        ),
    )
    storage.put("repo", "unfinished", 0, chunk(payload))
    with TestClient(app) as api:
        response = api.get("/v1/data/artifacts/repo")
        assert response.status_code == 200
        assert [row["storageId"] for row in response.json()["artifacts"]] == [
            "unindexed"
        ]
        assert response.json()["incomplete"] == ["unfinished"]
        assert payload.decode() not in response.text
        storage.path("repo", "unsafe").symlink_to(tmp_path, target_is_directory=True)
        assert api.get("/v1/data/artifacts/repo").status_code == 409


def test_fsync_failure_never_reports_published_success(tmp_path, monkeypatch):
    storage = BackupStorage(tmp_path / "backups")
    payload = b"opaque bytes"
    storage.put("repo", "artifact", 0, chunk(payload))

    def fail(_):
        raise OSError("simulated directory fsync failure")

    monkeypatch.setattr(storage, "durable_parents", fail)
    with pytest.raises(OSError, match="fsync failure"):
        storage.publish(
            "repo",
            "artifact",
            Manifest(
                chunks=[
                    {"index": 0, "size": len(payload), "sha256": chunk(payload).sha256}
                ]
            ),
        )
    assert storage.path("repo", "artifact").joinpath("0").read_bytes() == payload
