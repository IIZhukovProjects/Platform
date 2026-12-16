"""Existing agent: durable receipts, fences, path isolation and opaque backups."""

import base64
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

from agent.src.settings import Settings
from agent.src.tasks.data.backups import BackupStorage, Chunk, Manifest
from agent.src.tasks.runtime import DataRuntime, DataTask


def test_data_tasks_do_not_persist_plaintext_and_reject_stale_fence(
    tmp_path, monkeypatch
):
    settings = Settings.load(tmp_path, "test-agent-token-that-is-long-enough")
    runtime = DataRuntime(settings)
    monkeypatch.setattr(runtime, "perform", lambda root, action, payload: {"ok": True})
    request = DataTask(
        taskId="first",
        instanceId="cluster",
        fence=3,
        action="inspect",
        payload=json.dumps({"password": "sensitive-password"}),
    )
    runtime.submit(request)
    for _ in range(100):
        if runtime.status("first")["status"] == "succeeded":
            break
        time.sleep(0.01)
    assert runtime.status("first")["status"] == "succeeded"
    assert b"sensitive-password" not in runtime.db.read_bytes()
    assert runtime.submit(request)["status"] == "succeeded"
    with pytest.raises(HTTPException):
        runtime.submit(
            request.model_copy(
                update={"payload": __import__("pydantic").SecretStr("different")}
            )
        )
    with runtime.instance("cluster", 4):
        pass
    with pytest.raises(ValueError, match="Stale"):
        with runtime.instance("cluster", 3):
            pass
    runtime.close()


def test_successor_inspect_advances_only_fence_and_uses_compose_ps(
    tmp_path, monkeypatch
):
    runtime = DataRuntime(
        Settings.load(tmp_path, "test-agent-token-that-is-long-enough")
    )
    calls = []

    def compose(root, *args):
        calls.append((root, args))
        return json.dumps(
            [
                {"Service": "logs", "State": "running"},
                {"Service": "metrics", "State": "running"},
            ]
        ).encode()

    monkeypatch.setattr(runtime, "compose", compose)
    task = DataTask(
        taskId="successor",
        instanceId="obs-mon-host-fixture",
        fence=4000002,
        action="inspect",
        payload="{}",
    )
    with runtime.instance(task.instanceId, 3000001) as root:
        (root / "compose.json").write_text("existing bundle")
        (root / "queue").mkdir()
        inode = (root / "queue").stat().st_ino
    try:
        runtime.submit(task)
        assert runtime.wait(task.taskId, 3)["status"] == "succeeded"
        assert runtime.submit(task)["status"] == "succeeded"
        assert calls == [(root, ("ps", "--format", "json"))]
        assert (root / "fence").read_text() == "4000002"
        assert (root / "compose.json").read_text() == "existing bundle"
        assert (root / "queue").stat().st_ino == inode
        with pytest.raises(ValueError, match="Stale"):
            with runtime.instance(task.instanceId, 4000001):
                pytest.fail("A lower fence re-entered the instance")
    finally:
        runtime.close()


def test_backup_chunks_are_atomic_and_published_only_after_verification(tmp_path):
    storage = BackupStorage(tmp_path)
    payload = b"opaque encrypted bytes"
    body = Chunk(
        contentBase64=base64.b64encode(payload).decode(),
        sha256=hashlib.sha256(payload).hexdigest(),
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: storage.put("target", "backup", 0, body), range(4)))
    with pytest.raises(HTTPException):
        storage.put(
            "target",
            "backup",
            0,
            Chunk(contentBase64="eA==", sha256=hashlib.sha256(b"x").hexdigest()),
        )
    entry = {"index": 0, "size": len(payload), "sha256": body.sha256}
    assert storage.publish("target", "backup", Manifest(chunks=[entry]))["verified"]
    assert storage.publish("target", "backup", Manifest(chunks=[entry]))["verified"]
    with pytest.raises(HTTPException):
        storage.put("target", "backup", 1, body)
    with pytest.raises(ValueError):
        storage.path("../escape", "backup")
    storage.put("target", "corrupt", 0, body)
    (storage.path("target", "corrupt") / "0").write_bytes(b"corrupt")
    with pytest.raises(HTTPException):
        storage.publish("target", "corrupt", Manifest(chunks=[entry]))
