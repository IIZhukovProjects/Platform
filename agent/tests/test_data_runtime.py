"""Existing agent: durable receipts, fences, path isolation and opaque backups."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import time
import pytest
from fastapi import HTTPException
from agent.src.settings import Settings
from agent.src.tasks.data_runtime import DataRuntime,DataTask
from agent.src.tasks.backup_storage import BackupStorage,Chunk,Manifest


def test_data_tasks_do_not_persist_plaintext_and_reject_stale_fence(tmp_path,monkeypatch):
    settings=Settings.load(tmp_path,"test-agent-token-that-is-long-enough")
    runtime=DataRuntime(settings)
    monkeypatch.setattr(runtime,"perform",lambda root,action,payload:{"ok":True})
    request=DataTask(taskId="first",instanceId="cluster",fence=3,action="inspect",payload=json.dumps({"password":"sensitive-password"}))
    runtime.submit(request)
    for _ in range(100):
        if runtime.status("first")["status"]=="succeeded":break
        time.sleep(.01)
    assert runtime.status("first")["status"]=="succeeded"
    assert b"sensitive-password" not in runtime.db.read_bytes()
    assert runtime.submit(request)["status"]=="succeeded"
    with pytest.raises(HTTPException): runtime.submit(request.model_copy(update={"payload":__import__('pydantic').SecretStr('different')}))
    with runtime.instance("cluster",4): pass
    with pytest.raises(ValueError,match="Stale"):
        with runtime.instance("cluster",3): pass
    runtime.close()


def test_backup_chunks_are_atomic_and_published_only_after_verification(tmp_path):
    storage=BackupStorage(tmp_path)
    payload=b"opaque encrypted bytes"
    body=Chunk(contentBase64=base64.b64encode(payload).decode(),sha256=hashlib.sha256(payload).hexdigest())
    with ThreadPoolExecutor(max_workers=4) as pool: list(pool.map(lambda _:storage.put("target","backup",0,body),range(4)))
    with pytest.raises(HTTPException): storage.put("target","backup",0,Chunk(contentBase64="eA==",sha256=hashlib.sha256(b"x").hexdigest()))
    entry={"index":0,"size":len(payload),"sha256":body.sha256}
    assert storage.publish("target","backup",Manifest(chunks=[entry]))["verified"]
    assert storage.publish("target","backup",Manifest(chunks=[entry]))["verified"]
    with pytest.raises(HTTPException): storage.put("target","backup",1,body)
    with pytest.raises(ValueError): storage.path("../escape","backup")
    storage.put("target","corrupt",0,body)
    (storage.path("target","corrupt")/"0").write_bytes(b"corrupt")
    with pytest.raises(HTTPException): storage.publish("target","corrupt",Manifest(chunks=[entry]))
