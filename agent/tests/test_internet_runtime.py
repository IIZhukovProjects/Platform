"""VPN actions use the existing durable task protocol and a fixed local module."""

import json
import threading
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from agent.src.modules import internet
from agent.src.settings import Settings
from agent.src.tasks.runtime import DataRuntime, DataTask


def payload():
    return {
        "nodeId": "gateway",
        "controllerView": {},
        "catalog": {},
        "sequence": 1,
        "selections": {},
    }


def receipt():
    return {
        "nodeId": "gateway",
        "revision": 1,
        "generation": 1,
        "deviceRevision": 1,
        "devicePolicyHash": "hash",
        "validUntil": 12345,
        "peers": 0,
    }


def wait(runtime, task):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        result = runtime.status(task)
        if result["status"] not in {"queued", "running"}:
            return result
        time.sleep(0.01)
    pytest.fail("Task did not finish")


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    value = DataRuntime(Settings.load(tmp_path, "test-agent-token-that-is-long-enough"))
    monkeypatch.setattr(internet, "available", lambda: True)
    yield value
    value.close()


def test_fixed_program_private_temporary_file_and_durable_receipt(runtime, monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert argv[:5] == [
            str(internet.PROGRAM),
            "-I",
            "-m",
            "vpn_node.control",
            "--request",
        ]
        path = Path(argv[5])
        assert path.stat().st_mode & 0o777 == 0o600
        assert json.loads(path.read_text()) == payload()
        assert kwargs == {"timeout": 120}
        return json.dumps(receipt()).encode()

    monkeypatch.setattr(runtime, "run", run)
    request = DataTask(
        taskId="wg-1",
        instanceId="internet-node-gateway",
        fence=1,
        action="internet-wg",
        payload=json.dumps(payload()),
    )
    runtime.submit(request)
    assert wait(runtime, "wg-1")["result"] == receipt()
    assert not Path(calls[0][-1]).exists()
    assert runtime.submit(request)["status"] == "succeeded"
    assert len(calls) == 1
    altered = request.model_copy(update={"fence": 2})
    with pytest.raises(HTTPException):
        runtime.submit(altered)


def test_wrong_node_unknown_fields_missing_package_and_bad_receipt_are_closed(
    runtime, monkeypatch
):
    calls = []
    monkeypatch.setattr(runtime, "run", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(ValueError, match="bound"):
        runtime.perform(runtime.root / "internet-node-other", "internet-wg", payload())
    with pytest.raises(ValueError, match="typed"):
        runtime.perform(
            runtime.root / "internet-node-gateway",
            "internet-wg",
            {**payload(), "argv": ["sh"]},
        )
    monkeypatch.setattr(internet, "available", lambda: False)
    with pytest.raises(ValueError, match="not installed"):
        runtime.perform(
            runtime.root / "internet-node-gateway", "internet-wg", payload()
        )
    assert not calls
    monkeypatch.setattr(internet, "available", lambda: True)
    for bad in (
        {**receipt(), "nodeId": "other"},
        {**receipt(), "privateKey": "sensitive-key"},
        "x" * 16385,
    ):
        monkeypatch.setattr(
            runtime,
            "run",
            lambda *args, value=bad, **kwargs: json.dumps(value).encode(),
        )
        with pytest.raises(ValueError):
            runtime.perform(
                runtime.root / "internet-node-gateway", "internet-wg", payload()
            )
        assert not (
            runtime.root / "internet-node-gateway" / "internet" / "request.json"
        ).exists()


def test_failed_apply_does_not_persist_payload_or_exception(runtime, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("sensitive-key")

    monkeypatch.setattr(runtime, "run", fail)
    private = {**payload(), "controllerView": {"secret": "sensitive-key"}}
    runtime.submit(
        DataTask(
            taskId="failed",
            instanceId="internet-node-gateway",
            fence=1,
            action="internet-wg",
            payload=json.dumps(private),
        )
    )
    result = wait(runtime, "failed")
    assert result["status"] == "failed"
    assert result["result"]["errorCode"] == "INTERNET_WG_APPLY_FAILED"
    assert b"sensitive-key" not in runtime.db.read_bytes()
    assert not (
        runtime.root
        / "instances"
        / "internet-node-gateway"
        / "internet"
        / "request.json"
    ).exists()


def test_vpn_revocation_lane_is_not_blocked_by_storage_tasks(runtime, monkeypatch):
    release = threading.Event()
    entered = [threading.Event(), threading.Event()]

    def perform(root, action, body):
        if action == "inspect":
            entered[int(body["index"])].set()
            release.wait(3)
        return {"ok": True}

    monkeypatch.setattr(runtime, "perform", perform)
    try:
        for index in range(2):
            runtime.submit(
                DataTask(
                    taskId=f"storage-{index}",
                    instanceId=f"storage-{index}",
                    fence=1,
                    action="inspect",
                    payload=json.dumps({"index": index}),
                )
            )
        assert all(event.wait(1) for event in entered)
        runtime.submit(
            DataTask(
                taskId="revoke",
                instanceId="internet-node-gateway",
                fence=2,
                action="internet-wg",
                payload=json.dumps(payload()),
            )
        )
        assert wait(runtime, "revoke")["status"] == "succeeded"
    finally:
        release.set()


def control_payload():
    return dict(
        nodeId="gateway",
        routeId="actrl_" + "a" * 32,
        gatewayVpsId="gateway",
        targetVpsId="exit",
        revision=1,
        incarnation=1,
        active=True,
        peerAddress="192.0.2.4",
        localPort=15000,
        expiresAt=2000000000,
        key="b" * 64,
    )


def test_control_action_uses_private_fixed_program_and_validates_receipt(
    runtime, monkeypatch
):
    monkeypatch.setattr(internet, "control_available", lambda: True)
    body = control_payload()
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert argv[:5] == [
            str(internet.PROGRAM),
            "-I",
            "-m",
            "vpn_node.control_services",
            "--request",
        ]
        file = Path(argv[5])
        assert file.stat().st_mode & 0o777 == 0o600
        assert json.loads(file.read_text()) == body and kwargs == {"timeout": 180}
        return json.dumps(
            {
                **{
                    key: body[key]
                    for key in (
                        "nodeId",
                        "routeId",
                        "revision",
                        "incarnation",
                        "active",
                        "expiresAt",
                    )
                },
                "status": "configured",
            }
        ).encode()

    monkeypatch.setattr(runtime, "run", run)
    task = DataTask(
        taskId="control-1",
        instanceId=internet.control_instance(body),
        fence=1,
        action="internet-control",
        payload=json.dumps(body),
    )
    runtime.submit(task)
    assert wait(runtime, "control-1")["status"] == "succeeded"
    assert (
        not Path(calls[0][-1]).exists()
        and body["key"].encode() not in runtime.db.read_bytes()
    )
    assert runtime.submit(task)["status"] == "succeeded" and len(calls) == 1
    with pytest.raises(ValueError, match="bound"):
        runtime.perform(runtime.root / "wrong", "internet-control", body)
    with pytest.raises(ValueError, match="typed"):
        runtime.perform(
            runtime.root / internet.control_instance(body),
            "internet-control",
            {**body, "argv": ["sh"]},
        )


def test_control_fence_and_failures_do_not_expose_psk(runtime, monkeypatch):
    monkeypatch.setattr(internet, "control_available", lambda: True)
    body = control_payload()

    def fail(*args, **kwargs):
        raise RuntimeError(body["key"])

    monkeypatch.setattr(runtime, "run", fail)
    for task_id, fence in [("bad-fence", 2), ("root-failure", 1)]:
        task = DataTask(
            taskId=task_id,
            instanceId=internet.control_instance(body),
            fence=fence,
            action="internet-control",
            payload=json.dumps(body),
        )
        runtime.submit(task)
        result = wait(runtime, task_id)
        assert (
            result["status"] == "failed"
            and result["result"]["errorCode"] == "INTERNET_CONTROL_APPLY_FAILED"
        )
        assert body["key"] not in json.dumps(result)
    assert body["key"].encode() not in runtime.db.read_bytes()
    assert not list(runtime.root.rglob("control-request.json"))


def transport_payload(operation="configure", generation=1, sequence=1):
    authority = dict(
        nodeId="gateway",
        generation=generation,
        revision=1,
        sequence=sequence,
        issuedAt=100,
        expiresAt=200,
        allocation={"id": "link_" + "a" * 32},
    )
    if operation == "configure":
        authority["carrierKey"] = "transport-private-test-key"
    return {
        "operation": operation,
        "enrollment" if operation == "configure" else "grant": authority,
    }


def test_transport_fixed_program_receipt_no_secret_cache_and_generation_instance(
    runtime, monkeypatch
):
    monkeypatch.setattr(internet, "transport_available", lambda: True)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert argv[:5] == [
            str(internet.PROGRAM),
            "-I",
            "-m",
            "vpn_node.transport_control",
            "--request",
        ]
        path = Path(argv[5])
        assert path.stat().st_mode & 0o777 == 0o600
        body = json.loads(path.read_text())
        authority = internet.transport_authority(body)
        result = {
            key: authority[key]
            for key in ("nodeId", "generation", "revision", "sequence", "expiresAt")
        }
        result.update(
            linkId=authority["allocation"]["id"],
            status={
                "configure": "configured",
                "inspect": "transport-healthy",
                "withdraw": "denied",
            }[body["operation"]],
        )
        if body["operation"] == "inspect":
            result.update(checkedAt=150, protocols=["icmp4", "icmp6"])
        return json.dumps(result).encode()

    monkeypatch.setattr(runtime, "run", run)
    for index, operation in enumerate(("configure", "inspect", "withdraw")):
        body = transport_payload(
            operation, sequence=2 if operation == "withdraw" else 1
        )
        task = DataTask(
            taskId="transport-" + str(index),
            instanceId=internet.transport_instance(body),
            fence=internet.transport_authority(body)["sequence"],
            action="internet-transport",
            payload=json.dumps(body),
        )
        runtime.submit(task)
        assert wait(runtime, task.taskId)["status"] == "succeeded"
        assert runtime.submit(task)["status"] == "succeeded"
    assert len(calls) == 3 and not list(runtime.root.rglob("transport-request.json"))
    assert b"transport-private-test-key" not in runtime.db.read_bytes()
    assert internet.transport_instance(
        transport_payload()
    ) != internet.transport_instance(transport_payload(generation=2))


def test_transport_bad_scope_fence_and_root_failure_are_redacted(runtime, monkeypatch):
    monkeypatch.setattr(internet, "transport_available", lambda: True)
    body = transport_payload()
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("transport-private-test-key")

    monkeypatch.setattr(runtime, "run", fail)
    for ident, instance, fence in (
        ("scope", "wrong", 1),
        ("fence", internet.transport_instance(body), 2),
        ("root", internet.transport_instance(body), 1),
    ):
        task = DataTask(
            taskId=ident,
            instanceId=instance,
            fence=fence,
            action="internet-transport",
            payload=json.dumps(body),
        )
        runtime.submit(task)
        result = wait(runtime, ident)
        assert (
            result["status"] == "failed"
            and result["result"]["errorCode"] == "INTERNET_TRANSPORT_ACTION_FAILED"
        )
        assert "transport-private-test-key" not in json.dumps(result)
    assert (
        len(calls) == 1 and b"transport-private-test-key" not in runtime.db.read_bytes()
    )
    assert not list(runtime.root.rglob("transport-request.json"))


def test_transport_rejects_unknown_or_false_health_receipt(runtime, monkeypatch):
    monkeypatch.setattr(internet, "transport_available", lambda: True)
    body = transport_payload("inspect")
    authority = internet.transport_authority(body)
    expected = {
        key: authority[key]
        for key in ("nodeId", "generation", "revision", "sequence", "expiresAt")
    }
    expected.update(
        linkId=authority["allocation"]["id"],
        status="transport-healthy",
        checkedAt=150,
        protocols=["icmp4", "icmp6"],
    )
    for altered in (
        {"checkedAt": 200},
        {"protocols": ["icmp4"]},
        {"privateKey": "not-public"},
        {"sequence": True},
        {"status": "configured"},
    ):
        monkeypatch.setattr(
            runtime,
            "run",
            lambda *args, value={**expected, **altered}, **kw: json.dumps(
                value
            ).encode(),
        )
        with pytest.raises(ValueError):
            runtime.perform(
                runtime.root / internet.transport_instance(body),
                "internet-transport",
                body,
            )
    assert not list(runtime.root.rglob("transport-request.json"))


def relay_payload(operation="configure", generation=1, revision=1, sequence=1):
    grant = dict(
        nodeId="gateway",
        componentId="a" * 24,
        role="proxy",
        generation=generation,
        revision=revision,
        sequence=sequence,
        expiresAt=time.time() + 120,
        policyDigest="b" * 64,
        layoutDigest="c" * 64,
    )
    return {
        "operation": operation,
        "grant": grant,
        **(
            {"configuration": {"tlsPrivateKey": "relay-private-test-key"}}
            if operation == "configure"
            else {}
        ),
    }


def test_relay_fixed_private_command_receipt_fencing_and_no_secret_database(
    runtime, monkeypatch
):
    monkeypatch.setattr(internet, "relay_available", lambda: True)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert argv[:5] == [
            str(internet.PROGRAM),
            "-I",
            "-m",
            "vpn_node.relay_control",
            "--request",
        ]
        path = Path(argv[5])
        assert path.stat().st_mode & 0o777 == 0o600 and kwargs == {"timeout": 180}
        body = json.loads(path.read_text())
        value = {
            **body["grant"],
            "status": {
                "configure": "configured",
                "inspect": "http-ready",
                "withdraw": "denied",
            }[body["operation"]],
        }
        if body["operation"] == "inspect":
            value.update(protocol="http-relay-admission-v1", checkedAt=time.time())
        return json.dumps(value).encode()

    monkeypatch.setattr(runtime, "run", run)
    for index, operation in enumerate(("configure", "inspect", "withdraw")):
        body = relay_payload(operation, sequence=2 if operation == "withdraw" else 1)
        task = DataTask(
            taskId="relay-" + str(index),
            instanceId=internet.relay_instance(body),
            fence=internet.relay_fence(body),
            action="internet-relay",
            payload=json.dumps(body),
        )
        runtime.submit(task)
        assert wait(runtime, task.taskId)["status"] == "succeeded"
        assert runtime.submit(task)["status"] == "succeeded"
    assert len(calls) == 3 and not list(runtime.root.rglob("relay-request.json"))
    assert b"relay-private-test-key" not in runtime.db.read_bytes()
    assert internet.relay_instance(relay_payload()) != internet.relay_instance(
        relay_payload(generation=2)
    )
    assert internet.relay_fence(relay_payload(revision=2)) > internet.relay_fence(
        relay_payload(sequence=2**32 - 1)
    )


def test_relay_bad_scope_fence_capability_and_root_error_are_closed_and_redacted(
    runtime, monkeypatch
):
    monkeypatch.setattr(internet, "relay_available", lambda: True)
    body = relay_payload()
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("relay-private-test-key")

    monkeypatch.setattr(runtime, "run", fail)
    for identifier, instance, fence in [
        ("scope", "wrong", internet.relay_fence(body)),
        ("fence", internet.relay_instance(body), 1),
        ("root", internet.relay_instance(body), internet.relay_fence(body)),
    ]:
        runtime.submit(
            DataTask(
                taskId=identifier,
                instanceId=instance,
                fence=fence,
                action="internet-relay",
                payload=json.dumps(body),
            )
        )
        result = wait(runtime, identifier)
        assert (
            result["status"] == "failed"
            and result["result"]["errorCode"] == "INTERNET_RELAY_ACTION_FAILED"
        )
        assert "relay-private-test-key" not in json.dumps(result)
    assert len(calls) == 1 and b"relay-private-test-key" not in runtime.db.read_bytes()
    monkeypatch.setattr(internet, "relay_available", lambda: False)
    with pytest.raises(ValueError, match="not installed"):
        internet.apply_relay(runtime, runtime.root, body)
    assert not list(runtime.root.rglob("relay-request.json"))


def test_relay_false_health_and_private_receipts_rejected(runtime, monkeypatch):
    monkeypatch.setattr(internet, "relay_available", lambda: True)
    body = relay_payload("inspect")
    expected = {
        **body["grant"],
        "status": "http-ready",
        "protocol": "http-relay-admission-v1",
        "checkedAt": time.time(),
    }
    for altered in [
        {"checkedAt": float("nan")},
        {"checkedAt": time.time() - 31},
        {"checkedAt": body["grant"]["expiresAt"]},
        {"protocol": "ready"},
        {"policyDigest": "d" * 64},
        {"role": "exit"},
        {"sequence": True},
        {"privateKey": "secret"},
    ]:
        monkeypatch.setattr(
            runtime,
            "run",
            lambda *args, value={**expected, **altered}, **kw: json.dumps(
                value
            ).encode(),
        )
        with pytest.raises(ValueError):
            runtime.perform(
                runtime.root / internet.relay_instance(body), "internet-relay", body
            )
    assert not list(runtime.root.rglob("relay-request.json"))


def forward_payload(operation="configure", sequence=1, generation=1):
    grant = dict(
        nodeId="gateway",
        generation=generation,
        revision=1,
        sequence=sequence,
        issuedAt=100.0,
        expiresAt=400.0,
        catalogRevision=1,
        catalogHash="sha256:" + "a" * 64,
        paths=[],
    )
    return dict(
        operation=operation,
        grant=grant,
        **(
            {"configuration": {"neverPersist": "private-forward-test-value"}}
            if operation == "configure"
            else {}
        ),
    )


def test_forward_fixed_command_exact_receipt_fence_and_no_payload_persistence(
    runtime, monkeypatch
):
    monkeypatch.setattr(internet, "forward_available", lambda: True)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert argv[:5] == [
            str(internet.PROGRAM),
            "-I",
            "-m",
            "vpn_node.wg_forward_control",
            "--request",
        ]
        path = Path(argv[5])
        assert path.stat().st_mode & 0o777 == 0o600
        body = json.loads(path.read_text())
        return json.dumps(
            {
                **internet.forward_authority(body),
                "status": "configured"
                if body["operation"] == "configure"
                else "denied",
                "installedTuples": 0,
            }
        ).encode()

    monkeypatch.setattr(runtime, "run", run)
    for i, op in enumerate(("configure", "withdraw")):
        body = forward_payload(op, sequence=i + 1)
        task = DataTask(
            taskId="fwd-" + str(i),
            instanceId=internet.forward_instance(body),
            fence=internet.forward_fence(body),
            action="internet-wg-forward",
            payload=json.dumps(body),
        )
        runtime.submit(task)
        assert wait(runtime, task.taskId)["status"] == "succeeded"
        assert runtime.submit(task)["status"] == "succeeded"
    assert len(calls) == 2 and not list(runtime.root.rglob("forward-request.json"))
    assert b"private-forward-test-value" not in runtime.db.read_bytes()
    assert internet.forward_instance(forward_payload()) != internet.forward_instance(
        forward_payload(generation=2)
    )


def test_forward_bad_scope_fence_capability_and_receipts_fail_closed(
    runtime, monkeypatch
):
    monkeypatch.setattr(internet, "forward_available", lambda: True)
    body = forward_payload()
    calls = []

    def run(*a, **k):
        calls.append(True)
        raise RuntimeError("private-forward-test-value")

    monkeypatch.setattr(runtime, "run", run)
    for i, instance, fence in [
        ("scope", "wrong", internet.forward_fence(body)),
        ("fence", internet.forward_instance(body), 1),
        ("root", internet.forward_instance(body), internet.forward_fence(body)),
    ]:
        runtime.submit(
            DataTask(
                taskId=i,
                instanceId=instance,
                fence=fence,
                action="internet-wg-forward",
                payload=json.dumps(body),
            )
        )
        result = wait(runtime, i)
        assert (
            result["status"] == "failed"
            and result["result"]["errorCode"] == "INTERNET_WG_FORWARD_FAILED"
        )
        assert "private-forward-test-value" not in json.dumps(result)
    assert len(calls) == 1 and not list(runtime.root.rglob("forward-request.json"))
    good = {
        **internet.forward_authority(body),
        "status": "configured",
        "installedTuples": 0,
    }
    for change in (
        {"sequence": True},
        {"installedTuples": True},
        {"installedTuples": 1},
        {"grantDigest": "f" * 64},
        {"privateKey": "secret"},
    ):
        monkeypatch.setattr(
            runtime, "run", lambda *a, v={**good, **change}, **k: json.dumps(v).encode()
        )
        with pytest.raises(ValueError):
            internet.apply_forward(runtime, runtime.root, body)
    monkeypatch.setattr(internet, "forward_available", lambda: False)
    with pytest.raises(ValueError, match="not installed"):
        internet.apply_forward(runtime, runtime.root, body)


def test_forward_duplicate_while_running_executes_once_and_rejects_changed_payload(
    runtime, monkeypatch
):
    monkeypatch.setattr(internet, "forward_available", lambda: True)
    started = threading.Event()
    release = threading.Event()
    calls = []
    body = forward_payload()

    def run(*args, **kwargs):
        calls.append(True)
        started.set()
        assert release.wait(3)
        return json.dumps(
            {
                **internet.forward_authority(body),
                "status": "configured",
                "installedTuples": 0,
            }
        ).encode()

    monkeypatch.setattr(runtime, "run", run)
    task = DataTask(
        taskId="forward-retry",
        instanceId=internet.forward_instance(body),
        fence=internet.forward_fence(body),
        action="internet-wg-forward",
        payload=json.dumps(body),
    )
    try:
        runtime.submit(task)
        assert started.wait(2)
        assert runtime.submit(task)["status"] == "running"
        changed = DataTask(
            taskId=task.taskId,
            instanceId=task.instanceId,
            fence=task.fence,
            action=task.action,
            payload=json.dumps(forward_payload(sequence=2)),
        )
        with pytest.raises(HTTPException) as error:
            runtime.submit(changed)
        assert error.value.status_code == 409
    finally:
        release.set()
    assert wait(runtime, task.taskId)["status"] == "succeeded"
    assert runtime.submit(task)["status"] == "succeeded" and len(calls) == 1


def test_relay_origin_receipt_is_bounded_public_and_exit_only(runtime, monkeypatch):
    monkeypatch.setattr(internet, "relay_available", lambda: True)
    body = relay_payload("inspect")
    body["grant"]["role"] = "exit"
    now = time.time()
    health = dict(
        protocol="tls-origin-v1",
        issuedAt=now,
        validUntil=now + 15,
        families=["ipv4", "ipv6"],
        targets={"api": ["ipv4"]},
    )
    expected = {
        **body["grant"],
        "status": "http-ready",
        "protocol": "http-relay-admission-v1",
        "checkedAt": now,
        "originHealth": health,
    }
    monkeypatch.setattr(
        runtime, "run", lambda *args, **kw: json.dumps(expected).encode()
    )
    assert internet.apply_relay(runtime, runtime.root, body) == expected
    for changed in (
        {"privateKey": "not-public"},
        {"families": ["ipv4", "ipv4"]},
        {"targets": {"api": ["ipv5"]}},
        {"issuedAt": float("nan")},
        {"validUntil": now - 1},
        {"validUntil": now + 31},
    ):
        altered = {**expected, "originHealth": {**health, **changed}}
        monkeypatch.setattr(
            runtime,
            "run",
            lambda *args, value=altered, **kw: json.dumps(value).encode(),
        )
        with pytest.raises(ValueError):
            internet.apply_relay(runtime, runtime.root, body)
    proxy = {**body, "grant": {**body["grant"], "role": "proxy"}}
    monkeypatch.setattr(
        runtime,
        "run",
        lambda *args, **kw: json.dumps({**expected, "role": "proxy"}).encode(),
    )
    with pytest.raises(ValueError):
        internet.apply_relay(runtime, runtime.root, proxy)
    assert not list(runtime.root.rglob("relay-request.json"))


def test_relay_metrics_are_public_bounded_and_not_private_task_input(
    runtime, monkeypatch
):
    monkeypatch.setattr(internet, "relay_available", lambda: True)
    body = relay_payload("inspect")
    now = time.time()
    frame = dict(
        protocol="relay-metrics-v1",
        runId="a" * 32,
        startedAt=now - 60,
        observedAt=now,
        uploadBytes=0,
        downloadBytes=1024,
        connections=1,
        denied=0,
        transportErrors=0,
        activeConnections=0,
    )
    expected = {
        **body["grant"],
        "status": "http-ready",
        "protocol": "http-relay-admission-v1",
        "checkedAt": now,
        "relayMetrics": frame,
    }
    monkeypatch.setattr(
        runtime, "run", lambda *args, **kw: json.dumps(expected).encode()
    )
    assert internet.apply_relay(runtime, runtime.root, body) == expected
    for changed in (
        {"privateKey": "must-not-return"},
        {"uploadBytes": -1},
        {"connections": True},
        {"runId": "client-or-target"},
        {"observedAt": now - 11},
        {"observedAt": float("nan")},
    ):
        altered = {**expected, "relayMetrics": {**frame, **changed}}
        monkeypatch.setattr(
            runtime,
            "run",
            lambda *args, value=altered, **kw: json.dumps(value).encode(),
        )
        with pytest.raises(ValueError):
            internet.apply_relay(runtime, runtime.root, body)
    assert not list(runtime.root.rglob("relay-request.json"))


def test_wg_metric_receipt_known_zero_and_private_field_rejection(
    runtime, monkeypatch, tmp_path
):
    sample = dict(
        protocol="wireguard-metrics-v1",
        counterEpoch="a" * 32,
        observedAt=time.time(),
        peers=0,
        recentHandshakePeers=0,
        latestHandshakeAt=None,
        uploadBytes=0,
        downloadBytes=0,
    )
    value = {**receipt(), "wireguardMetrics": sample}
    monkeypatch.setattr(
        runtime, "run", lambda *args, **kwargs: json.dumps(value).encode()
    )
    node = internet.InternetNode(runtime, tmp_path)
    assert node.apply(payload())["wireguardMetrics"] == sample
    sample["privateKey"] = "forbidden"
    with pytest.raises(ValueError):
        node.apply(payload())
    assert not (node.root / "request.json").exists()


def test_transport_metrics_receipt_and_private_field_refusal(runtime, monkeypatch):
    monkeypatch.setattr(internet, "transport_available", lambda: True)
    body = transport_payload("inspect")
    authority = internet.transport_authority(body)
    frame = dict(
        protocol="transport-metrics-v1",
        counterEpoch="a" * 32,
        observedAt=150,
        receivedBytes=0,
        sentBytes=1024,
        receiveErrors=0,
        transmitErrors=0,
        receiveDrops=0,
        transmitDrops=0,
        probes={
            f: dict(sent=3, received=2, rttMinMs=1.0, rttAvgMs=2.0, rttMaxMs=3.0)
            for f in ("ipv4", "ipv6")
        },
    )
    result = {
        k: authority[k]
        for k in ("nodeId", "generation", "revision", "sequence", "expiresAt")
    }
    result.update(
        linkId=authority["allocation"]["id"],
        status="transport-healthy",
        checkedAt=150,
        protocols=["icmp4", "icmp6"],
        transportMetrics=frame,
    )
    monkeypatch.setattr(
        runtime, "run", lambda *args, **kwargs: json.dumps(result).encode()
    )
    assert (
        internet.apply_transport(runtime, runtime.root, body)["transportMetrics"][
            "receivedBytes"
        ]
        == 0
    )
    frame["endpoint"] = "never-export"
    with pytest.raises(ValueError):
        internet.apply_transport(runtime, runtime.root, body)
    assert not list(runtime.root.rglob("transport-request.json"))


def test_missing_dns_capability_refuses_direct_policy_before_command(
    runtime, monkeypatch
):
    monkeypatch.setattr(internet, "dns_available", lambda: False)
    calls = []
    monkeypatch.setattr(runtime, "run", lambda *a, **kw: calls.append(a))
    direct = {
        **payload(),
        "controllerView": {
            "configuration": {
                "ingresses": [{"vpsId": "gateway", "directProfileId": "ru"}]
            }
        },
    }
    with pytest.raises(ValueError, match="DNS capability"):
        runtime.perform(runtime.root / "internet-node-gateway", "internet-wg", direct)
    assert calls == []


def test_agent_binds_dns_proof_to_exact_request_and_current_listener(
    runtime, monkeypatch
):
    import hashlib

    from agent.src.modules.dns_receipt import PROTOCOL, request_digest

    now = time.time()
    direct = {
        **payload(),
        "controllerView": {
            "revision": 1,
            "configuration": {
                "ownerGeneration": 1,
                "ingresses": [
                    {
                        "vpsId": "gateway",
                        "interface": "wg-internet",
                        "directProfileId": "ru",
                        "serverAddresses": ["10.88.0.1/16", "fd42:88::1/64"],
                    }
                ],
            },
        },
    }
    proof = dict(
        protocol=PROTOCOL,
        nodeId="gateway",
        interface="wg-internet",
        componentId=hashlib.sha256(b"gateway:wg-internet").hexdigest()[:24],
        requestHash=request_digest(direct),
        generation=1,
        revision=1,
        sequence=1,
        checkedAt=now,
        validUntil=now + 60,
        boundSockets=4,
        metrics=dict(requestsTotal=0, answersTotal=0, failedTotal=0, inflight=0),
    )
    value = {**receipt(), "peers": 1, "validUntil": now + 600, "gatewayDNS": proof}
    monkeypatch.setattr(internet, "dns_available", lambda: True)
    monkeypatch.setattr(runtime, "run", lambda *a, **kw: json.dumps(value).encode())
    assert (
        runtime.perform(runtime.root / "internet-node-gateway", "internet-wg", direct)
        == value
    )
    for mutation in ("hash", "version", "missing"):
        bad = {**value, "gatewayDNS": dict(proof)}
        if mutation == "hash":
            bad["gatewayDNS"]["requestHash"] = "sha256:" + "a" * 64
        elif mutation == "version":
            bad["gatewayDNS"]["sequence"] = 2
        else:
            bad.pop("gatewayDNS")
        monkeypatch.setattr(
            runtime, "run", lambda *a, result=bad, **kw: json.dumps(result).encode()
        )
        with pytest.raises(ValueError):
            runtime.perform(
                runtime.root / "internet-node-gateway", "internet-wg", direct
            )
