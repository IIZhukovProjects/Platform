import sys
import time

import pytest
from fastapi.testclient import TestClient

from agent.src.app import create_app
from agent.src.infrastructure.storage import Receipts

from .support import wait

TOKEN = "test-agent-token-that-is-not-a-production-secret"
HEADERS = {"Authorization": "Bearer " + TOKEN}


@pytest.fixture
def agent(tmp_path):
    with TestClient(
        client=("127.0.0.1", 50000), app=create_app(tmp_path, TOKEN), headers=HEADERS
    ) as client:
        yield client


def command(client, identity, script, **extra):
    return client.post(
        "/v1/commands",
        json={"commandId": identity, "argv": [sys.executable, "-c", script], **extra},
    )


def test_authentication_and_observation(agent):
    assert agent.get("/healthz", headers={"Authorization": ""}).json() == {
        "status": "ok"
    }
    assert (
        agent.get("/v1/system", headers={"Authorization": "Bearer wrong"}).status_code
        == 401
    )
    data = agent.get("/v1/system").json()
    assert data["memory"]["totalBytes"] > 0
    assert data["disk"]["totalBytes"] > 0
    assert data["cpu"]["cores"] > 0


def test_real_subprocess_logs_and_idempotency(agent):
    assert command(agent, "one", 'print("hello")').status_code == 202
    assert wait(agent, "one")["status"] == "succeeded"
    assert command(agent, "one", 'print("hello")').json()["status"] == "succeeded"
    assert command(agent, "one", 'print("other")').status_code == 409
    logs = agent.get("/v1/commands/one/logs", params={"limit": 3}).json()
    assert logs["data"] == "hel" and logs["nextCursor"] == 3 and logs["hasMore"]
    assert (
        agent.get("/v1/commands/one/logs", params={"cursor": 3}).json()["data"]
        == "lo\n"
    )


def test_receipts_survive_restart(tmp_path):
    with TestClient(
        client=("127.0.0.1", 50000), app=create_app(tmp_path, TOKEN), headers=HEADERS
    ) as client:
        command(client, "saved", "print(42)")
        assert wait(client, "saved")["status"] == "succeeded"
    with TestClient(
        client=("127.0.0.1", 50000), app=create_app(tmp_path, TOKEN), headers=HEADERS
    ) as client:
        assert client.get("/v1/commands/saved").json()["status"] == "succeeded"
        assert client.get("/v1/commands/saved/logs").json()["data"] == "42\n"


def test_failure_timeout_and_bounded_logs(agent):
    command(agent, "exit", "raise SystemExit(3)")
    assert wait(agent, "exit")["exitCode"] == 3
    assert wait(agent, "exit")["status"] == "failed"
    command(agent, "timeout", "import time; time.sleep(10)", timeoutSeconds=0.05)
    assert wait(agent, "timeout")["error"] == "Command timed out"
    command(agent, "bounded", 'print("x"*10000)', maxOutputBytes=1024)
    result = wait(agent, "bounded")
    assert result["outputBytes"] == 1024 and result["truncated"]


def test_cancel_running(agent):
    command(agent, "cancel", "import time; time.sleep(10)")
    assert agent.post("/v1/commands/cancel/cancel").status_code == 200
    assert wait(agent, "cancel")["status"] == "cancelled"
    assert agent.post("/v1/commands/cancel/cancel").status_code == 409


def test_shutdown_marks_interrupted_command(tmp_path):
    with TestClient(
        client=("127.0.0.1", 50000), app=create_app(tmp_path, TOKEN), headers=HEADERS
    ) as client:
        command(client, "interrupted", "import time; time.sleep(10)")
        for _ in range(50):
            if client.get("/v1/commands/interrupted").json()["status"] == "running":
                break
            time.sleep(0.01)
    with TestClient(
        client=("127.0.0.1", 50000), app=create_app(tmp_path, TOKEN), headers=HEADERS
    ) as client:
        assert (
            client.get("/v1/commands/interrupted").json()["status"] == "needs_attention"
        )


def test_recovery_never_fabricates_success(tmp_path):
    receipts = Receipts(tmp_path)
    with receipts.connect() as db:
        db.execute(
            "INSERT INTO commands(id,digest,status,created) VALUES(?,?,?,?)",
            ("lost", "hash", "running", time.time()),
        )
    with TestClient(
        client=("127.0.0.1", 50000), app=create_app(tmp_path, TOKEN), headers=HEADERS
    ) as client:
        assert client.get("/v1/commands/lost").json()["status"] == "needs_attention"


def test_no_token_fails_closed(monkeypatch, tmp_path):
    monkeypatch.delenv("PLATFORM_AGENT_TOKEN", raising=False)
    with pytest.raises(RuntimeError):
        create_app(tmp_path)


def test_terminal_disabled_by_default(agent):
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with agent.websocket_connect("/v1/terminal", headers=HEADERS):
            pass


def test_enabled_terminal_executes_real_shell(monkeypatch, tmp_path):
    monkeypatch.setenv("PLATFORM_AGENT_TERMINAL_ENABLED", "true")
    with TestClient(
        client=("127.0.0.1", 50000), app=create_app(tmp_path, TOKEN), headers=HEADERS
    ) as client:
        with client.websocket_connect("/v1/terminal", headers=HEADERS) as socket:
            socket.send_json(
                {"type": "input", "data": "printf '%s%s\\n' PTY_ EXECUTED; exit\n"}
            )
            received = ""
            for _ in range(15):
                item = socket.receive_json()
                received += item.get("data", "")
                if "PTY_EXECUTED" in received:
                    break
            assert "PTY_EXECUTED" in received


def test_system_reports_bounded_container_inventory_without_env(tmp_path, monkeypatch):
    import json

    from fastapi.testclient import TestClient

    from agent.src.app import create_app

    binary = tmp_path / "docker"
    row = {
        "ID": "a" * 64,
        "Names": "owned-web",
        "Image": "repo@sha256:" + "b" * 64,
        "State": "running",
        "Status": "Up 10 seconds",
        "Ports": "10.77.0.1:18080->8080/tcp",
        "Labels": "platform.managed=true",
        "Env": ["SECRET=not-for-observations"],
    }
    binary.write_text("#!/bin/sh\nprintf '%s\\n' '" + json.dumps(row) + "'\n")
    binary.chmod(448)
    monkeypatch.setenv("PATH", str(tmp_path))
    token = "test-observation-token-at-least-24"
    with TestClient(
        client=("127.0.0.1", 50000), app=create_app(tmp_path / "state", token)
    ) as client:
        response = client.get(
            "/v1/system", headers={"Authorization": "Bearer " + token}
        )
        assert response.status_code == 200
        docker = response.json()["docker"]
        assert docker["availability"] == "available"
        assert docker["runningCount"] == 1
        assert docker["containers"][0]["Names"] == "owned-web"
        assert "not-for-observations" not in response.text
        assert client.get("/v1/system/observation").status_code == 401
        summary = client.get(
            "/v1/system/observation", headers={"Authorization": "Bearer " + token}
        ).json()
        assert summary["docker"] == {"runningCount": 1}
        assert summary["memory"]["availableBytes"] > 0
        assert "stages" not in summary["configuration"]
        assert "owned-web" not in json.dumps(summary)


def test_only_used_management_routes_are_exposed(agent):
    schema = agent.get("/openapi.json").json()
    paths = schema["paths"]
    assert "/v1/projects/{identity}/deploy" not in paths
    assert "/v1/projects/{identity}/status" not in paths
    assert "/v1/docker/info" not in paths
    assert "/v1/docker/containers/{identity}/restart" not in paths
    assert not any("/v1/ingress/projects/" in path for path in paths)
    assert not any(path.startswith("/v1/projects") for path in paths)
    assert "/v1/delivery/inventory" in paths
    assert (
        agent.post(
            "/v1/projects/demo/deploy", json={"commandId": "removed", "compose": {}}
        ).status_code
        == 404
    )
    assert (
        agent.post("/v1/projects/missing/down", json={"commandId": "down"}).status_code
        == 404
    )
    assert (
        agent.post(
            "/v1/services/not-allowed/actions",
            json={"commandId": "svc", "action": "restart"},
        ).status_code
        == 403
    )
