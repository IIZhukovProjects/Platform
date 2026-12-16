import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent.src.app import create_app as create_agent
from agent.src.infrastructure.errors import AgentError as HTTPException
from agent.src.modules.identity import TokenState, reset_token_state

TOKEN = "agent-test-token-long-enough-for-controller"
NEW = "new-agent-test-token-long-enough-for-rotation"
ADMIN = "controller-admin-test-token"


@pytest.fixture
def bridge(tmp_path):
    with TestClient(
        client=("127.0.0.1", 50000), app=create_agent(tmp_path / "agent", TOKEN)
    ) as client:
        yield (client, tmp_path / "agent")


def test_hash_only_tokens_rotation_and_restart(tmp_path):
    state_ = TokenState(tmp_path, TOKEN)
    identity = state_.identity
    assert state_.verify(TOKEN)
    assert state_.prepare("rotation", NEW)["phase"] == "prepared"
    assert state_.verify(TOKEN) and (not state_.verify(NEW))
    assert state_.commit("rotation", NEW)["generation"] == 2
    assert state_.verify(NEW) and (not state_.verify(TOKEN))
    assert state_.commit("rotation", NEW)["generation"] == 2
    reloaded = TokenState(tmp_path, TOKEN)
    assert (
        reloaded.identity == identity
        and reloaded.verify(NEW)
        and (not reloaded.verify(TOKEN))
    )
    assert NEW.encode() not in Path(tmp_path / "lifecycle.sqlite3").read_bytes()
    reloaded.revoke()
    assert not TokenState(tmp_path, TOKEN).verify(NEW)
    recovered = reset_token_state(tmp_path, TOKEN)
    assert recovered["identity"] == identity and recovered["credentialGeneration"] == 3
    assert TokenState(tmp_path, NEW).verify(TOKEN)


def test_pending_credential_is_not_authorized_for_normal_commands(bridge):
    client, _ = bridge
    response = client.post(
        "/v1/lifecycle/credentials/prepare",
        json={"rotationId": "rotate", "newToken": NEW},
        headers={"Authorization": "Bearer " + TOKEN},
    )
    assert response.status_code == 200
    assert NEW not in response.text
    assert (
        client.get("/v1/system", headers={"Authorization": "Bearer " + NEW}).status_code
        == 401
    )
    assert (
        client.post(
            "/v1/lifecycle/credentials/commit",
            json={"rotationId": "rotate"},
            headers={"Authorization": "Bearer " + TOKEN},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/v1/lifecycle/credentials/commit",
            json={"rotationId": "rotate"},
            headers={"Authorization": "Bearer " + NEW},
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/v1/system", headers={"Authorization": "Bearer " + TOKEN}
        ).status_code
        == 401
    )
    assert (
        client.get("/v1/system", headers={"Authorization": "Bearer " + NEW}).status_code
        == 200
    )


def test_remote_revoke_terminates_active_command(bridge):
    import sys

    client, root = bridge
    response = client.post(
        "/v1/commands",
        json={
            "commandId": "running",
            "argv": [sys.executable, "-c", "import time; time.sleep(120)"],
        },
        headers={"Authorization": "Bearer " + TOKEN},
    )
    assert response.status_code == 202
    for _ in range(100):
        if client.app.state.receipts.get("running")["status"] == "running":
            break
        time.sleep(0.01)
    assert (
        client.post(
            "/v1/lifecycle/revoke",
            json={"commandId": "revoke"},
            headers={"Authorization": "Bearer " + TOKEN},
        ).status_code
        == 200
    )
    assert client.app.state.receipts.get("running")["status"] == "needs_attention"


def test_expired_pending_rotation_and_id_reuse_are_rejected(tmp_path):
    state_ = TokenState(tmp_path, TOKEN)
    state_.prepare("one", NEW)
    with pytest.raises(HTTPException):
        state_.prepare("two", "other-token-that-is-long-enough")
    state_.change(lambda value: value["pending"].update(expiresAt=time.time() - 1))
    with pytest.raises(HTTPException):
        state_.commit("one", NEW)
    assert state_.verify(TOKEN)


def test_restart_supervisor_receipt_is_idempotent_across_new_process(
    tmp_path, monkeypatch
):
    calls = []

    class Process:
        returncode = 0

        async def wait(self):
            return 0

    async def spawn(*argv, **kwargs):
        calls.append(argv)
        return Process()

    monkeypatch.setattr(
        "agent.src.infrastructure.process.asyncio.create_subprocess_exec", spawn
    )
    headers = {"Authorization": "Bearer " + TOKEN}
    with TestClient(
        client=("127.0.0.1", 50000), app=create_agent(tmp_path, TOKEN)
    ) as client:
        first = client.post(
            "/v1/lifecycle/restart", json={"commandId": "restart-one"}, headers=headers
        )
        assert first.status_code == 202 and first.json()["status"] == "queued"
        assert (
            client.post(
                "/v1/lifecycle/restart",
                json={"commandId": "restart-one"},
                headers=headers,
            ).json()
            == first.json()
        )
        assert len(calls) == 1
    with TestClient(
        client=("127.0.0.1", 50000), app=create_agent(tmp_path, TOKEN)
    ) as client:
        receipt = client.post(
            "/v1/lifecycle/restart", json={"commandId": "restart-one"}, headers=headers
        ).json()
        assert receipt["status"] == "observed"
        assert len(calls) == 1
    assert calls[0][0] == "systemd-run" and calls[0][-3:] == (
        "/bin/systemctl",
        "restart",
        "platform-agent",
    )


def test_detach_revokes_credentials_only_after_supervisor_accepts(
    tmp_path, monkeypatch
):
    calls = []

    class Process:
        returncode = 0

        async def wait(self):
            return 0

    async def spawn(*argv, **kwargs):
        calls.append(argv)
        return Process()

    monkeypatch.setattr(
        "agent.src.infrastructure.process.asyncio.create_subprocess_exec", spawn
    )
    headers = {"Authorization": "Bearer " + TOKEN}
    with TestClient(
        client=("127.0.0.1", 50000), app=create_agent(tmp_path, TOKEN)
    ) as client:
        response = client.post(
            "/v1/lifecycle/detach", json={"commandId": "detach-one"}, headers=headers
        )
        assert response.status_code == 200 and response.json()["status"] == "scheduled"
        assert client.get("/v1/identity", headers=headers).status_code == 401
    assert calls[0][-4:] == ("/bin/systemctl", "disable", "--now", "platform-agent")


def test_detach_supervisor_failure_keeps_agent_accessible(tmp_path, monkeypatch):
    class Process:
        returncode = 1

        async def wait(self):
            return 1

    async def spawn(*argv, **kwargs):
        return Process()

    monkeypatch.setattr(
        "agent.src.infrastructure.process.asyncio.create_subprocess_exec", spawn
    )
    headers = {"Authorization": "Bearer " + TOKEN}
    with TestClient(
        client=("127.0.0.1", 50000), app=create_agent(tmp_path, TOKEN)
    ) as client:
        assert (
            client.post(
                "/v1/lifecycle/detach",
                json={"commandId": "detach-failed"},
                headers=headers,
            ).status_code
            == 503
        )
        assert client.get("/v1/identity", headers=headers).status_code == 200


def test_identity_closes_connection_after_each_use(tmp_path):
    import sqlite3

    state = TokenState(tmp_path, TOKEN)
    with state.connect() as connection:
        assert connection.execute("SELECT 1").fetchone() == (1,)
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")
    assert state.verify(TOKEN)
