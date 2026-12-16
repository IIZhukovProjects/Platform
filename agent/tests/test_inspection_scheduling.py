"""Health receipts avoid unrelated mutation queues without bypassing fences."""

import json
from threading import Event

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from agent.src.modules.internet import transport_authority, transport_instance
from agent.src.settings import Settings
from agent.src.tasks.runtime import DataRuntime, DataTask, install_data_routes

from .test_internet_runtime import transport_payload


def task(identity, operation="configure", generation=1, sequence=1):
    body = transport_payload(operation, generation=generation, sequence=sequence)
    return DataTask(
        taskId=identity,
        instanceId=transport_instance(body),
        fence=transport_authority(body)["sequence"],
        action="internet-transport",
        payload=json.dumps(body),
    )


def test_readonly_probe_does_not_wait_for_unrelated_mutations_and_writers_stay_serial(
    tmp_path, monkeypatch
):
    runtime = DataRuntime(
        Settings.load(tmp_path, "inspection-test-token-that-is-long-enough")
    )
    entered = Event()
    release = Event()
    second = Event()
    calls = []

    def perform(root, action, body):
        calls.append(body["operation"])
        if body["operation"] == "inspect":
            return {"checkedAt": 123}
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        else:
            second.set()
        return {"configured": True}

    monkeypatch.setattr(runtime, "perform", perform)
    try:
        runtime.submit(task("writer-one"))
        assert entered.wait(2)
        runtime.submit(task("writer-two", generation=2))
        runtime.submit(task("health", "inspect", generation=3))
        assert runtime.wait("health", 2)["result"] == {"checkedAt": 123}
        assert not second.is_set()
        release.set()
        assert runtime.wait("writer-two", 2)["status"] == "succeeded"
        assert calls.count("inspect") == 1
    finally:
        release.set()
        runtime.close()


def test_inspection_lane_preserves_instance_fence_and_cannot_overtake_same_instance(
    tmp_path, monkeypatch
):
    runtime = DataRuntime(
        Settings.load(tmp_path, "inspection-test-token-that-is-long-enough")
    )
    entered = Event()
    release = Event()
    reads = []

    def perform(root, action, body):
        if body["operation"] == "configure":
            entered.set()
            assert release.wait(5)
        else:
            reads.append(body)
        return {"ok": True}

    monkeypatch.setattr(runtime, "perform", perform)
    try:
        runtime.submit(task("new-writer", sequence=2))
        assert entered.wait(2)
        runtime.submit(task("old-probe", "inspect", sequence=1))
        assert runtime.wait("old-probe", 0.1)["status"] in ("queued", "running")
        release.set()
        assert runtime.wait("old-probe", 2)["status"] == "failed"
        assert not reads
    finally:
        release.set()
        runtime.close()


def test_bounded_post_wait_reuses_original_durable_receipt_and_rejects_unbounded_wait(
    tmp_path, monkeypatch
):
    app = FastAPI()
    install_data_routes(
        app,
        lambda: None,
        Settings.load(tmp_path, "inspection-test-token-that-is-long-enough"),
    )
    runtime = app.state.data_runtime
    calls = []
    sample = [123]

    def perform(*args):
        calls.append(1)
        return {"checkedAt": sample[0]}

    monkeypatch.setattr(runtime, "perform", perform)
    body = {
        "taskId": "wait-original",
        "instanceId": "wait-instance",
        "fence": 1,
        "action": "inspect",
        "payload": "{}",
    }
    try:
        with TestClient(app) as client:
            r = client.post("/v1/data/tasks?waitSeconds=2", json=body)
            assert r.status_code == 202 and r.json()["status"] == "succeeded"
            sample[0] = 456
            replay = client.post("/v1/data/tasks?waitSeconds=2", json=body)
            assert (
                replay.json() == r.json()
                and replay.json()["result"]["checkedAt"] == 123
                and len(calls) == 1
            )
            rejected = client.post(
                "/v1/data/tasks?waitSeconds=6", json={**body, "taskId": "unbounded"}
            )
            assert rejected.status_code == 422
            with pytest.raises(HTTPException):
                runtime.status("unbounded")
    finally:
        runtime.close()
