"""Session reads share native auth/tasks but never the WG apply instance/fence."""

import json
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from agent.src.modules import internet
from agent.src.settings import Settings
from agent.src.tasks.runtime import DataRuntime, DataTask


def payload():
    return dict(
        nodeId="gateway",
        sequence=1,
        deviceRevision=3,
        devicePolicyHash="sha256:" + "1" * 64,
        resumeEpoch=None,
        afterCursor=0,
        limit=32,
        controllerView=dict(
            revision=2,
            issuedAt=1000.0,
            validUntil=1060.0,
            configuration={"ownerGeneration": 1},
        ),
    )


def receipt(p):
    return dict(
        nodeId=p["nodeId"],
        revision=2,
        generation=1,
        sequence=p["sequence"],
        deviceRevision=3,
        devicePolicyHash=p["devicePolicyHash"],
        validUntil=1060.0,
        reset=True,
        samplingPaused=False,
        page=dict(
            protocol="wireguard-sessions-v1",
            epoch="a" * 32,
            observedAt=1001.0,
            fromCursor=0,
            throughCursor=0,
            more=False,
            events=[],
        ),
    )


def wait(runtime, identity):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        value = runtime.status(identity)
        if value["status"] not in ("queued", "running"):
            return value
        time.sleep(0.01)
    pytest.fail("Session task did not finish")


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    item = DataRuntime(
        Settings.load(tmp_path, "test-session-agent-token-is-long-enough")
    )
    monkeypatch.setattr(internet, "session_available", lambda: True)
    yield item
    item.close()


def task(identity, p, **change):
    return DataTask(
        taskId=identity,
        instanceId=internet.session_instance(p),
        fence=internet.session_fence(p),
        action="internet-wg-sessions",
        payload=json.dumps(p),
        **change,
    )


def test_fixed_reader_private_file_durable_receipt_and_distinct_apply_namespace(
    runtime, monkeypatch
):
    p = payload()
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert argv[:5] == [
            str(internet.PROGRAM),
            "-I",
            "-m",
            "vpn_node.session_control",
            "--request",
        ]
        path = Path(argv[5])
        assert path.stat().st_mode & 0o777 == 0o600
        assert json.loads(path.read_text()) == p and kwargs == {"timeout": 30}
        return json.dumps(receipt(p)).encode()

    monkeypatch.setattr(runtime, "run", run)
    current = task("sessions-1", p)
    runtime.submit(current)
    assert wait(runtime, "sessions-1")["result"] == receipt(p)
    assert runtime.submit(current)["status"] == "succeeded" and len(calls) == 1
    assert not Path(calls[0][-1]).exists()
    assert not (runtime.root / "instances" / "internet-node-gateway").exists()
    with pytest.raises(HTTPException):
        runtime.submit(current.model_copy(update={"fence": current.fence + 1}))


@pytest.mark.parametrize(
    "change", ["fence", "instance", "extra", "feature", "private", "hash", "cursor"]
)
def test_wrong_fence_scope_missing_capability_or_private_result_is_closed(
    runtime, monkeypatch, change
):
    p = payload()
    calls = []
    value = receipt(p)
    if change == "extra":
        p["argv"] = ["sh"]
    if change == "feature":
        monkeypatch.setattr(internet, "session_available", lambda: False)
    if change == "private":
        value["privateKey"] = "controlled-never-export"
    if change == "hash":
        value["devicePolicyHash"] = "sha256:" + "2" * 64
    if change == "cursor":
        value["reset"] = False
        value["page"]["fromCursor"] = True

    def run(*args, **kwargs):
        calls.append(args)
        return json.dumps(value).encode()

    monkeypatch.setattr(runtime, "run", run)
    current = task("sessions-invalid", p)
    if change == "fence":
        current = current.model_copy(update={"fence": 1})
    if change == "instance":
        current = current.model_copy(update={"instanceId": "internet-node-gateway"})
    runtime.submit(current)
    done = wait(runtime, "sessions-invalid")
    assert (
        done["status"] == "failed"
        and done["result"]["errorCode"] == "INTERNET_WG_SESSIONS_FAILED"
    )
    assert "controlled-never-export" not in json.dumps(
        done
    ) and "privateKey" not in json.dumps(done)
    if change in ("fence", "instance", "extra", "feature"):
        assert calls == []
