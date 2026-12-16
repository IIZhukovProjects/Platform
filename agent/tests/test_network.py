import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from agent.src.app import create_app
from agent.src.modules.configuration import Ingress, agent_firewall_script
from agent.src.settings import Settings

from .support import HEADERS, TOKEN


@pytest.fixture
def mesh(tmp_path, monkeypatch):
    monkeypatch.setenv("PLATFORM_AGENT_PRIVATE_IP", "10.77.0.3")
    monkeypatch.setenv("PLATFORM_AGENT_INGRESS_CONFIG", str(tmp_path / "nginx.conf"))
    monkeypatch.setenv("PLATFORM_AGENT_TERMINAL_ENABLED", "true")
    return create_app(tmp_path, TOKEN)


def test_wg_source_and_token_are_both_required(mesh):
    with TestClient(mesh, client=("10.77.0.2", 50000)) as client:
        assert client.get("/v1/identity", headers=HEADERS).status_code == 200
        assert client.get("/v1/identity").status_code == 401
        assert client.get("/v1/lifecycle", headers=HEADERS).status_code == 404
    with TestClient(mesh, client=("203.0.113.9", 50000)) as client:
        assert client.get("/healthz").status_code == 403
        assert (
            client.get(
                "/v1/identity", headers={**HEADERS, "X-Forwarded-For": "10.77.0.2"}
            ).status_code
            == 403
        )
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect("/v1/terminal", headers=HEADERS):
                pass
        assert exc.value.code == 1008
    with TestClient(mesh, client=("127.0.0.1", 50000)) as client:
        assert client.get("/healthz").status_code == 403


def test_settings_are_a_startup_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("PLATFORM_AGENT_TERMINAL_ENABLED", "true")
    settings = Settings.load(tmp_path, TOKEN)
    monkeypatch.setenv("PLATFORM_AGENT_TERMINAL_ENABLED", "false")
    assert settings.terminal_enabled is True
    assert settings.port == 1111 and settings.host == "127.0.0.1"
    assert "PLATFORM_AGENT_TOKEN" not in settings.process_environment
    assert settings.allows_peer("127.0.0.1")
    assert not settings.allows_peer("10.77.0.2")
    assert not settings.allows_peer("testclient")


def test_public_bind_and_other_ports_are_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("PLATFORM_AGENT_HOST", "0.0.0.0")
    with pytest.raises(ValueError):
        Settings.load(tmp_path, TOKEN)
    monkeypatch.delenv("PLATFORM_AGENT_HOST")
    monkeypatch.setenv("PLATFORM_AGENT_PORT", "8080")
    with pytest.raises(ValueError):
        Settings.load(tmp_path, TOKEN)
    with pytest.raises(ValidationError):
        Ingress(listenPorts=[1111])


def test_firewall_script_is_valid_and_limits_input_interface():
    script = agent_firewall_script("10.77.0.0/24", "10.77.0.3")
    subprocess.run(["/bin/sh", "-n"], input=script, text=True, check=True)
    assert "-i wg-platform -s 10.77.0.0/24 -d 10.77.0.3 -j ACCEPT" in script
    assert "-A PLATFORM-AGENT -i lo -s 10.77.0.3 -d 10.77.0.3 -j ACCEPT" in script
    assert "-A PLATFORM-AGENT -j DROP" in script
    assert "--dport 1111" in script and "--ctorigdstport 1111" in script


def test_main_runs_without_installation_from_another_directory(tmp_path):
    main = Path(__file__).resolve().parents[1] / "main.py"
    result = subprocess.run(
        [sys.executable, str(main), "--help"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert "configure" in result.stdout
