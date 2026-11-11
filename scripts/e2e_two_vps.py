"""Live control-on-VPS1/agent-on-VPS2 acceptance. Credentials stay outside reports."""

from __future__ import annotations
import argparse
from contextlib import contextmanager
import base64
import hashlib
import json
import os
from pathlib import Path
import time
from uuid import uuid4
import httpx
import paramiko
from platform_backend.infrastructure.ssh import connect_ssh as _connect
from platform_backend.infrastructure.tunnel import Tunnel
from deploy_control import read_env

ROOT = Path(os.getenv("PLATFORM_REPO_ROOT", str(Path(__file__).resolve().parents[1])))
NODES = Path(os.getenv("PLATFORM_VPS_FILES", str(ROOT / "vps")))
TRUST = Path(os.getenv("PLATFORM_E2E_TRUST", "/tmp/platform-e2e-state"))
PROOF = Path(os.getenv("PLATFORM_E2E_PROOF", "/tmp/platform-e2e-proof.json"))
ENV_FILE = Path(
    os.getenv(
        "PLATFORM_ENV_FILE", str(Path.home() / ".config/platform/pilot/config.env")
    )
)


def credential(node):
    return {
        "ssh_host": (NODES / node / "ip").read_text().strip(),
        "ssh_user": "root",
        "password": (NODES / node / "password").read_text().strip(),
    }


def fingerprint(host):
    keys = paramiko.HostKeys(str(TRUST / "known_hosts"))
    entry = keys.lookup(host)
    if not entry:
        raise RuntimeError("Inspect the SSH key before onboarding")
    key = next(iter(entry.values()))
    return "SHA256:" + base64.b64encode(
        hashlib.sha256(key.asbytes()).digest()
    ).decode().rstrip("=")


def record(**values):
    proof = json.loads(PROOF.read_text()) if PROOF.exists() else {}
    proof.update(values)
    fd = os.open(PROOF, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(proof, stream, indent=2)
        stream.write("\n")


@contextmanager
def platform():
    client, _ = _connect(credential("vps1"), TRUST)
    tunnel = Tunnel(client, ("127.0.0.1", 8000))
    api = httpx.Client(
        base_url="http://127.0.0.1:" + str(tunnel.server.server_address[1]),
        headers={
            "Authorization": "Bearer " + read_env(ENV_FILE)["PLATFORM_CONTROL_TOKEN"]
        },
        timeout=120,
        trust_env=False,
    )
    try:
        api.get("/readyz").raise_for_status()
        yield api
    finally:
        api.close()
        tunnel.close()


def call(api, method, path, body=None, key=None, headers=None):
    for attempt in range(3):
        try:
            response = api.request(
                method,
                "/api/v1" + path,
                json=body,
                headers={"Idempotency-Key": key or uuid4().hex, **(headers or {})},
            )
            break
        except httpx.TransportError:
            if method != "GET" or attempt == 2:
                raise
            time.sleep(1)

    if response.status_code >= 400:
        raise RuntimeError(
            f"{method} {path}: {response.status_code} {response.text[:1200]}"
        )
    return response.json()


def wait(api, response, expected="succeeded"):
    identity = response["data"]["id"]
    deadline = time.monotonic() + 1800
    previous = None
    while time.monotonic() < deadline:
        value = call(api, "GET", "/operations/" + identity)["entities"]["operations"][
            identity
        ]
        if value["status"] != previous:
            print(value["kind"], identity, value["status"], flush=True)
            previous = value["status"]
        if value["status"] not in ("queued", "running"):
            if value["status"] != expected:
                raise RuntimeError(json.dumps(value))
            return value
        time.sleep(2)
    raise RuntimeError("Deadline; inspect operation " + identity)


def agent_host(api):
    ip = credential("vps2")["ssh_host"]
    hosts = call(api, "GET", "/vps")["entities"]["vps"]
    return next(h for h in hosts.values() if h["ssh"]["host"] == ip)


def command(api, host, argv, expected="succeeded", timeout=120):
    operation = wait(
        api,
        call(
            api,
            "POST",
            "/vps/" + host + "/commands",
            {"argv": argv, "timeoutSeconds": timeout},
        ),
        expected,
    )
    logs = call(api, "GET", "/vps/" + host + "/commands/" + operation["id"] + "/logs")
    return operation, logs


def onboard(api):
    incoming = credential("vps2")
    try:
        host = agent_host(api)
        print("Existing VPS:", host["id"], host["preparationState"], flush=True)
        if host["preparationState"] != "ready":
            operations = call(api, "GET", "/operations?vpsId=" + host["id"])[
                "entities"
            ]["operations"].values()
            pending = next(
                (
                    o
                    for o in operations
                    if o["kind"] == "vps.onboard"
                    and o["status"] in ("queued", "running")
                ),
                None,
            )
            if not pending:
                raise RuntimeError(
                    "Previous onboarding is terminal; inspect its receipt before recovery"
                )
            wait(api, {"data": {"id": pending["id"]}})
    except StopIteration:
        response = call(
            api,
            "POST",
            "/vps",
            {
                "name": "agent-vps2",
                "ssh": {
                    "host": incoming["ssh_host"],
                    "username": "root",
                    "password": incoming["password"],
                    "expectedFingerprint": fingerprint(incoming["ssh_host"]),
                },
            },
            key="two-vps-onboard-v1",
        )
        record(onboardOperation=response["data"]["id"])
        wait(api, response)
        host = agent_host(api)
    record(
        agentHostId=host["id"],
        agentIp=host["addresses"]["privateIpv4"],
        platformNode="vps1",
        agentNode="vps2",
    )
    print("Enrolled:", host["id"], host["addresses"]["privateIpv4"], flush=True)


def prepare(api):
    host = agent_host(api)["id"]
    response = call(
        api,
        "POST",
        "/vps/" + host + "/prepare",
        {},
        key=os.getenv("PLATFORM_E2E_PREPARE_KEY", "two-vps-reprepare-v1"),
    )
    record(prepareOperation=response["data"]["id"])
    wait(api, response)
    host = agent_host(api)
    record(
        agentHostId=host["id"],
        agentIp=host["addresses"]["privateIpv4"],
        platformNode="vps1",
        agentNode="vps2",
    )


def verify(api):
    host = agent_host(api)["id"]
    observation_op = wait(api, call(api, "POST", "/vps/" + host + "/observations", {}))
    observation = call(api, "GET", "/vps/" + host + "/observations")["observation"]
    assert (
        observation["cpu"]["cores"] > 0
        and observation["memory"]["totalBytes"] > 0
        and observation["disk"]["totalBytes"] > 0
    )
    assert observation["_transport"] == {"mode": "wireguard", "degraded": False}, (
        observation["_transport"]
    )
    configuration = call(api, "GET", "/vps/" + host + "/configuration/status")
    assert configuration["phase"] == "applied" and configuration["drift"] == "in_sync"
    operation, logs = command(api, host, ["uname", "-s"])
    assert logs["data"].strip() == "Linux"
    failed, _ = command(api, host, ["sh", "-c", "exit 7"], expected="failed")
    record(
        observationOperation=observation_op["id"],
        commandOperation=operation["id"],
        failedCommandOperation=failed["id"],
        transport=observation["_transport"],
        cpuCores=observation["cpu"]["cores"],
        memoryBytes=observation["memory"]["totalBytes"],
        diskBytes=observation["disk"]["totalBytes"],
    )
    print(
        "Real metrics, command/logs, nonzero exit and direct WireGuard verified",
        flush=True,
    )


def action(api, host, name, key=None):
    current = call(api, "GET", "/vps/" + host + "/agent")
    return wait(
        api,
        call(
            api,
            "POST",
            "/vps/" + host + "/agent/" + name,
            {},
            key=key,
            headers={"If-Match": json.dumps(str(current["revision"]))},
        ),
    )


def upgrade(api):
    host = agent_host(api)["id"]
    operation = action(
        api,
        host,
        "upgrade",
        key=os.getenv("PLATFORM_E2E_UPGRADE_KEY", "two-vps-agent-resolver-v2"),
    )
    record(upgradeOperation=operation["id"])
    print("Agent source/configurator upgrade confirmed", flush=True)


def metric_reads(api, host):
    history = call(api, "GET", "/vps/" + host + "/metrics")
    assert history["meta"]["mock"] is False
    values = list(history["entities"]["metricSeries"].values())
    assert len(values) == 3 and all(value["points"] for value in values)
    shared = call(
        api,
        "GET",
        "/metrics?targetType=vps&targetId=" + host + "&metrics=memory_used_bytes",
    )
    assert next(iter(shared["entities"]["metricSeries"].values()))["points"]
    record(metricSeriesFromRealAgent=True)


def management(api):
    host = agent_host(api)["id"]
    current = agent_host(api)
    original = current["labels"]
    changed = call(
        api,
        "PATCH",
        "/vps/" + host,
        {"labels": {**original, "e2e-role": "agent"}},
        headers={"If-Match": json.dumps(str(current["revision"]))},
    )
    updated = changed["entities"]["vps"][host]
    assert call(api, "GET", "/vps?labels=e2e-role=agent")["data"]
    assert call(api, "GET", "/vps?preparationState=failed")["data"] == []
    # Connection check performs no credential authentication; confirm the exact challenge.
    check = wait(api, call(api, "POST", "/vps/" + host + "/connection-checks", {}))
    result = check["result"]
    assert result["presentedFingerprint"] == fingerprint(credential("vps2")["ssh_host"])
    call(
        api,
        "POST",
        "/vps/" + host + "/host-key-confirmations",
        {
            "challengeId": result["challengeId"],
            "fingerprint": result["presentedFingerprint"],
        },
    )
    revision = agent_host(api)["revision"]
    connection = call(
        api,
        "PATCH",
        "/vps/" + host + "/connection",
        {"password": credential("vps2")["password"]},
        headers={"If-Match": json.dumps(str(revision))},
    )
    assert "password" not in json.dumps(connection).lower()
    # Verify no secret is returned by write-only connection updates, not merely masked.
    assert credential("vps2")["password"] not in json.dumps(connection)
    current = agent_host(api)
    call(
        api,
        "PATCH",
        "/vps/" + host,
        {"labels": original},
        headers={"If-Match": json.dumps(str(current["revision"]))},
    )
    metric_reads(api, host)
    wait(
        api,
        call(
            api,
            "POST",
            "/vps/" + host + "/services/docker/actions",
            {"action": "status"},
        ),
    )
    timed, logs = command(api, host, ["sleep", "5"], expected="failed", timeout=1)
    assert (
        call(api, "GET", "/vps/" + host + "/commands/" + timed["id"])["error"]
        == "Command timed out"
    )
    sleeping = call(
        api, "POST", "/vps/" + host + "/commands", {"argv": ["sleep", "30"]}
    )
    identity = sleeping["data"]["id"]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        response = api.get("/api/v1/vps/" + host + "/commands/" + identity)
        if response.status_code == 200 and response.json()["status"] == "running":
            break
        time.sleep(0.3)
    else:
        raise RuntimeError("Sleep command did not become running")
    call(api, "POST", "/vps/" + host + "/commands/" + identity + "/cancel", {})
    wait(api, sleeping, expected="cancelled")
    assert (
        api.post(
            "/api/v1/vps/" + host + "/commands/" + identity + "/cancel", json={}
        ).status_code
        == 409
    )
    operation_rows = call(
        api, "GET", "/operations?vpsId=" + host + "&kind=vps.command&limit=2"
    )
    assert operation_rows["data"] and all(
        row["kind"] == "vps.command"
        for row in operation_rows["entities"]["operations"].values()
    )
    if operation_rows["page"]["hasMore"]:
        call(
            api,
            "GET",
            "/operations?vpsId="
            + host
            + "&kind=vps.command&limit=2&cursor="
            + operation_rows["page"]["nextCursor"],
        )
    record(
        connectionCheckOperation=check["id"],
        timeoutOperation=timed["id"],
        cancellationOperation=identity,
        managementApiVerified=True,
    )
    print(
        "Metadata, connection trust/credential, metrics, service status, timeout/cancel and history verified",
        flush=True,
    )


def configuration(api):
    host = agent_host(api)["id"]
    original = call(api, "GET", "/vps/" + host + "/configuration")["desired"]["spec"]
    operations = []
    for enabled in (False, True):
        current = call(api, "GET", "/vps/" + host + "/configuration")
        result = wait(
            api,
            call(
                api,
                "PUT",
                "/vps/" + host + "/configuration",
                {
                    "packages": original["packages"],
                    "ingress": original["ingress"],
                    "terminalEnabled": enabled,
                },
                headers={"If-Match": json.dumps(str(current["revision"]))},
            ),
        )
        operations.append(result["id"])
        status = call(api, "GET", "/vps/" + host + "/configuration/status")
        assert status["phase"] == "applied" and status["drift"] == "in_sync"
        if not enabled:
            assert (
                api.post("/api/v1/terminal-sessions", json={"vpsId": host}).status_code
                == 409
            )
    assert (
        len(call(api, "GET", "/vps/" + host + "/configuration-versions")["items"]) >= 2
    )
    assert call(api, "GET", "/vps/" + host + "/observation-history")["items"]
    assert call(api, "GET", "/vps/" + host + "/audit-events")["items"]
    record(configurationOperations=operations)
    print(
        "Configuration generations, restart, terminal policy, history and applied configuration verified",
        flush=True,
    )


def lifecycle(api):
    host = agent_host(api)["id"]
    agent = call(api, "GET", "/vps/" + host + "/agent")
    identity = agent["remoteIdentity"]
    ids = [
        action(api, host, name)["id"]
        for name in ("check", "restart", "rotate-credential")
    ]
    dns = wait(
        api,
        call(
            api,
            "POST",
            "/network/records",
            {"name": "two-vps-rotation.apps.platform.internal", "ip": "10.77.0.3"},
        ),
    )
    revoked = action(api, host, "revoke")
    assert (
        api.post(
            "/api/v1/vps/" + host + "/commands",
            json={"argv": ["true"]},
            headers={"Idempotency-Key": uuid4().hex},
        ).status_code
        == 409
    )
    restored = action(api, host, "re-enroll")
    assert call(api, "GET", "/vps/" + host + "/agent")["remoteIdentity"] == identity
    command(api, host, ["uname", "-s"])
    record(
        lifecycleOperations=ids,
        postRotationDnsOperation=dns["id"],
        revokeOperation=revoked["id"],
        reenrollOperation=restored["id"],
    )
    print(
        "Check/restart/rotation/revoke/re-enroll and preserved identity verified",
        flush=True,
    )


def terminal(api):
    import asyncio
    import shlex
    import websockets

    host = agent_host(api)["id"]
    created = call(api, "POST", "/terminal-sessions", {"vpsId": host})
    identity = created["data"]["id"]
    marker = "two-vps-real-pty-" + uuid4().hex

    async def run():
        url = (
            str(api.base_url).replace("http://", "ws://").rstrip("/")
            + "/api/v1/terminal-sessions/"
            + identity
            + "/stream"
        )
        async with websockets.connect(
            url, origin="http://localhost:8000", open_timeout=20, max_size=16384
        ) as socket:
            await socket.send(
                json.dumps({"type": "authenticate", "token": created["connectToken"]})
            )
            ready = json.loads(await asyncio.wait_for(socket.recv(), 20))
            assert ready["type"] == "ready", ready
            text = (
                "python3 -c "
                + shlex.quote(
                    "print(bytes.fromhex('" + marker.encode().hex() + "').decode())"
                )
                + "\n"
            )
            await socket.send(
                json.dumps({"type": "resize", "columns": 100, "rows": 30})
            )
            await socket.send(json.dumps({"type": "input", "data": text}))
            output = ""
            while marker not in output:
                message = json.loads(await asyncio.wait_for(socket.recv(), 20))
                output += message.get("data", "")
            assert marker in output
            response = api.delete("/api/v1/terminal-sessions/" + identity)
            assert response.status_code == 204
        assert "connectToken" not in json.dumps(
            call(api, "GET", "/terminal-sessions/" + identity)
        )

    asyncio.run(run())
    record(terminalSession=identity, realPtyVerified=True)
    print(
        "One-use browser grant, real PTY, resize, revoke and read metadata verified",
        flush=True,
    )


def metadata_replay(api):
    host = agent_host(api)
    incoming = credential("vps2")
    original = {
        "name": "agent-vps2",
        "ssh": {
            "host": incoming["ssh_host"],
            "username": "root",
            "password": incoming["password"],
            "expectedFingerprint": fingerprint(incoming["ssh_host"]),
        },
    }
    first = call(api, "POST", "/vps", original, key="two-vps-onboard-v1")
    original_operation = json.loads(PROOF.read_text()).get("onboardOperation")
    if original_operation is not None:
        assert first["data"]["id"] == original_operation
    else:
        record(onboardOperation=first["data"]["id"], replayedExistingRegistration=True)
    old_name = host["name"]
    renamed = call(
        api,
        "PATCH",
        "/vps/" + host["id"],
        {"name": "agent-vps2-e2e"},
        headers={"If-Match": json.dumps(str(host["revision"]))},
    )
    try:
        repeated = call(api, "POST", "/vps", original, key="two-vps-onboard-v1")
        assert repeated["data"] == first["data"]
        restored = wait(
            api,
            call(
                api,
                "POST",
                "/vps/" + host["id"] + "/prepare",
                {},
                key=os.getenv("PLATFORM_E2E_REPREPARE_KEY", "two-vps-reprepare-v1"),
            ),
        )
        assert any(
            h["domain"] == "agent-vps2.vps.platform.internal"
            for h in call(api, "GET", "/network")["hosts"]
            if h["id"] == host["id"]
        )
        record(
            reprepareOperation=restored["id"], immutableRegistrationReplayVerified=True
        )
    finally:
        current = agent_host(api)
        call(
            api,
            "PATCH",
            "/vps/" + host["id"],
            {"name": old_name},
            headers={"If-Match": json.dumps(str(current["revision"]))},
        )
    print(
        "Immutable registration replay, rename/stable DNS and reprepare verified",
        flush=True,
    )


def history(api):
    from platform_backend.modules.observability.models import AuditEvent

    host = agent_host(api)["id"]
    proof = json.loads(PROOF.read_text())
    wait(api, call(api, "POST", "/vps/" + host + "/observations", {}))
    command_id = proof["commandOperation"]
    logs = call(api, "GET", "/operations/" + command_id + "/logs")
    assert logs["source"] == "agent-command" and logs["data"].strip() == "Linux"
    workflow = call(api, "GET", "/operations/" + proof["upgradeOperation"] + "/logs")
    assert workflow["source"] == "workflow" and "upgrade" in workflow["data"]
    events = call(
        api, "GET", "/audit-events?targetType=vps&targetId=" + host + "&limit=2"
    )
    assert events["meta"]["mock"] is False and events["data"]
    for event in events["entities"]["auditEvents"].values():
        AuditEvent.model_validate(event)
    if events["page"]["hasMore"]:
        call(
            api,
            "GET",
            "/audit-events?targetType=vps&targetId="
            + host
            + "&limit=2&cursor="
            + events["page"]["nextCursor"],
        )
    agent = call(api, "GET", "/vps/" + host + "/agent")
    assert call(api, "GET", "/agents/" + agent["id"])["hostId"] == host
    all_agents = call(api, "GET", "/agents")["entities"]["agents"]
    assert agent["id"] in all_agents
    for path in ("configuration-versions", "observations", "audit-events"):
        assert call(api, "GET", "/agents/" + agent["id"] + "/" + path)["items"]
    assert call(api, "GET", "/operations/" + command_id + "/steps")["items"]
    current = agent_host(api)
    assert current["os"]["name"] == "Ubuntu" and current["os"]["version"] == "22.04"
    assert current["runtime"]["dockerVersion"] and current["runtime"]["composeVersion"]
    assert (
        current["capacity"]["cpuCores"] > 0 and current["usage"]["memoryUsedBytes"] > 0
    )
    public = json.dumps(
        {
            "vps": current,
            "config": call(api, "GET", "/vps/" + host + "/configuration"),
            "audit": events,
        }
    )
    assert all(credential(node)["password"] not in public for node in ("vps1", "vps2"))
    assert (
        api.patch(
            "/api/v1/vps/" + host,
            json={"labels": {"unexpected": "write"}},
            headers={"If-Match": '"0"'},
        ).status_code
        == 412
    )
    assert (
        api.post(
            "/api/v1/vps/" + host + "/commands",
            json={"argv": ["true"]},
            headers={"Authorization": "Bearer invalid", "Idempotency-Key": uuid4().hex},
        ).status_code
        == 401
    )
    assert api.get("/api/v1/vps/missing").status_code == 404
    record(
        historyAndContractsVerified=True,
        runtime=current["runtime"],
        distribution=current["os"],
    )
    print(
        "Real shared logs/audit, agent inventory/history, typed OS/runtime and 401/404/412 guards verified",
        flush=True,
    )


def observation_concurrency(api):
    host = agent_host(api)["id"]
    sleeping = call(
        api, "POST", "/vps/" + host + "/commands", {"argv": ["sleep", "20"]}
    )
    identity = sleeping["data"]["id"]
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        command_state = call(api, "GET", "/operations/" + identity)["entities"][
            "operations"
        ][identity]
        if command_state["status"] == "running":
            break
        time.sleep(0.2)
    else:
        raise RuntimeError("Command was not dispatched")
    observed = wait(api, call(api, "POST", "/vps/" + host + "/observations", {}))
    assert (
        call(api, "GET", "/operations/" + identity)["entities"]["operations"][identity][
            "status"
        ]
        == "running"
    )
    call(
        api,
        "POST",
        "/operations/" + identity + "/cancel",
        {"reason": "E2E observation lane checked"},
    )
    wait(api, sleeping, expected="cancelled")
    limited = wait(
        api,
        call(
            api,
            "POST",
            "/vps/" + host + "/commands",
            {"argv": ["python3", "-c", 'print("x"*100000)'], "maxOutputBytes": 1024},
        ),
    )
    logs = call(
        api, "GET", "/vps/" + host + "/commands/" + limited["id"] + "/logs?limit=128"
    )
    assert (
        logs["truncated"]
        and len(logs["data"]) == 128
        and logs["hasMore"]
        and logs["nextCursor"] == 128
    )
    record(
        observationDuringCommand=observed["id"],
        operationCancelId=identity,
        boundedOutputOperation=limited["id"],
        concurrentMetricsVerified=True,
    )
    print(
        "Observation lane stays live during long commands; operation cancel and bounded log pagination verified",
        flush=True,
    )


def persistence(api):
    host = agent_host(api)["id"]
    before = call(api, "GET", "/vps/" + host + "/agent")
    config = call(api, "GET", "/vps/" + host + "/configuration")
    proof = json.loads(PROOF.read_text())
    remote, _ = _connect(credential("vps1"), TRUST)
    compose = "docker compose --env-file /etc/platform-control/config.env -p platform -f /opt/platform-control/current/compose.yaml"
    script = "/tmp/platform-replicas-" + uuid4().hex + ".py"

    def run(command):
        _, out, err = remote.exec_command(command, timeout=180)
        data = out.read().decode()
        error = err.read().decode()
        assert out.channel.recv_exit_status() == 0, error
        return data

    try:
        run(compose + " restart api worker")
        deadline = time.monotonic() + 90
        while True:
            try:
                api.get("/readyz").raise_for_status()
                break
            except httpx.HTTPError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)
        after = call(api, "GET", "/vps/" + host + "/agent")
        assert (before["id"], before["remoteIdentity"]) == (
            after["id"],
            after["remoteIdentity"],
        )
        persisted = call(api, "GET", "/vps/" + host + "/configuration")
        assert (
            persisted["desiredGeneration"]
            == config["desiredGeneration"]
            == persisted["appliedGeneration"]
        )
        run(
            compose
            + " run -d --no-deps --name platform-vps-replica-check api uvicorn platform_backend.app:create_app --factory --host 0.0.0.0 --port 8001"
        )
        sftp = remote.open_sftp()
        sftp.put(str(ROOT / "scripts/check_replicas.py"), script)
        sftp.chmod(script, 0o600)
        sftp.close()
        result = run(
            compose
            + " exec -T -e PLATFORM_REPLICA_HOST=agent-vps2 -e PLATFORM_PILOT_EXPECT_OPERATION="
            + proof["reprepareOperation"]
            + " api python - < "
            + script
        )
        checks = json.loads(result)
        handshake = run(compose + " exec -T mesh wg show wg0 latest-handshakes")
        timestamps = [
            int(line.split()[-1]) for line in handshake.splitlines() if line.strip()
        ]
        assert timestamps and all(0 < time.time() - stamp < 300 for stamp in timestamps)
        record(
            controlRestartPreservedState=True,
            twoApiReplicas=checks,
            liveMeshHandshake=True,
        )
        print(
            "API/worker restart, durable identity/configuration/history, two API replicas and current WG handshake verified",
            flush=True,
        )
    finally:
        run("docker rm -f platform-vps-replica-check >/dev/null 2>&1 || true")
        run("rm -f " + script)
        remote.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "phase",
        choices=[
            "onboard",
            "prepare",
            "verify",
            "upgrade",
            "management",
            "configuration",
            "lifecycle",
            "terminal",
            "metadata_replay",
            "history",
            "observation_concurrency",
            "persistence",
        ],
    )
    args = parser.parse_args()
    with platform() as api:
        globals()[args.phase](api)


if __name__ == "__main__":
    main()
