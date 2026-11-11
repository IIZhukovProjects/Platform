"""Local credential safety, HTTP identity, route validation and command encoding."""

import json

import httpx
import pytest
from platform_cli.client import Client, ClientError, load, private_write
from platform_cli.main import execute, parser
from platform_cli.vpn import keys, render


def test_client_login_uses_account_and_persists_only_private_state(tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/auth/login"):
            return httpx.Response(
                200,
                json={"session": {"csrfToken": "csrf"}, "user": {"id": "user"}},
                headers={
                    "set-cookie": "platform_session=session; HttpOnly; Secure; Path=/api/v1"
                },
            )
        return httpx.Response(200, json={"ok": True})

    client = Client(transport=httpx.MockTransport(handler))
    try:
        client.login("https://platform.example.test", "alice", "password")
        path = tmp_path / "private" / "credentials.json"
        private_write(path, json.dumps(client.state))
        assert path.stat().st_mode & 0o777 == 0o600
        assert load(path)["session"] == "session"
        client.state.update(apiUrl="http://10.78.0.1:8000", deviceId="device")
        client.request("POST", "/vps/id/commands", {"argv": ["echo", "$(not-a-shell)"]})
        assert requests[-1].headers["Cookie"] == "platform_session=session"
        assert requests[-1].headers["X-CSRF-Token"] == "csrf"
        assert requests[-1].headers["X-Platform-Device-Id"] == "device"
        assert "Authorization" not in requests[-1].headers
        assert requests[-1].headers["Idempotency-Key"]
        assert json.loads(requests[-1].content)["argv"][1] == "$(not-a-shell)"
    finally:
        client.close()


def test_vpn_config_has_only_validated_routes_and_private_keys_stay_local(tmp_path):
    private, public = keys(tmp_path / "key.json")
    assert keys(tmp_path / "key.json") == (private, public)
    info = {
        "device": {"address": "10.78.0.2"},
        "gatewayAddress": "10.78.0.1",
        "dns": "10.78.0.1",
        "apiUrl": "http://10.78.0.1:8000",
        "endpoint": "vpn.example.test:51821",
        "gatewayPublicKey": public,
        "allowedIps": ["10.78.0.1/32"],
    }
    config = render(private, info)
    assert "AllowedIPs = 10.78.0.1/32" in config
    assert "PostUp" not in config
    with pytest.raises(ClientError):
        render(private, {**info, "endpoint": "bad\nPostUp = arbitrary"})
    with pytest.raises(ClientError):
        render(private, {**info, "allowedIps": ["0.0.0.0/0"]})


def test_unsafe_credentials_and_insecure_login_rejected(tmp_path):
    p = tmp_path / "config.json"
    p.write_text("{}")
    p.chmod(0o644)
    with pytest.raises(ClientError):
        load(p)
    client = Client()
    try:
        with pytest.raises(ClientError):
            client.login("http://public.example.test", "a", "b")
    finally:
        client.close()


def test_exec_calls_existing_vps_api_without_shell(tmp_path, capsys):
    private_write(tmp_path / "credentials.json", json.dumps({"userId": "alice"}))
    calls = []

    class Fake:
        def __init__(self):
            self.state = {}

        def request(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {"data": {"id": "operation"}}

    args = parser().parse_args(
        [
            "--config-dir",
            str(tmp_path),
            "vps",
            "exec",
            "--no-wait",
            "vps_one",
            "--",
            "echo",
            "a;b",
        ]
    )
    assert execute(args, Fake()) == 0
    assert calls[0][0] == (
        "POST",
        "/vps/vps_one/commands",
        {"argv": ["echo", "a;b"], "timeoutSeconds": 60},
    )
    assert "operation" in capsys.readouterr().out


def test_cli_end_to_end_over_real_api_with_synthetic_agents(tmp_path, capsys):
    import getpass
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from mock.app import create_app
    from mock.runtime import PASSWORD

    app = create_app(delay=0)
    with TestClient(app, client=("10.78.0.2", 50000)) as server:

        class Bridge(httpx.BaseTransport):
            def handle_request(self, request):
                response = server.request(
                    request.method,
                    str(request.url),
                    content=request.content,
                    headers=dict(request.headers),
                )
                return httpx.Response(
                    response.status_code,
                    headers=response.headers,
                    content=response.content,
                    request=request,
                )

        client = Client(transport=Bridge())
        try:
            with patch.object(getpass, "getpass", return_value=PASSWORD):
                assert (
                    execute(
                        parser().parse_args(
                            [
                                "--config-dir",
                                str(tmp_path),
                                "login",
                                "--url",
                                "http://testserver",
                                "--login",
                                "admin",
                                "--allow-insecure-http",
                            ]
                        ),
                        client,
                    )
                    == 0
                )
            assert (
                execute(
                    parser().parse_args(
                        [
                            "--config-dir",
                            str(tmp_path),
                            "vpn",
                            "connect",
                            "--write-config-only",
                        ]
                    ),
                    client,
                )
                == 0
            )
            assert (
                execute(
                    parser().parse_args(["--config-dir", str(tmp_path), "vps", "list"]),
                    client,
                )
                == 0
            )
            assert (
                execute(
                    parser().parse_args(
                        [
                            "--config-dir",
                            str(tmp_path),
                            "vps",
                            "exec",
                            "vps_lectify",
                            "--",
                            "echo",
                            "hello",
                        ]
                    ),
                    client,
                )
                == 0
            )
            output = capsys.readouterr().out
            assert "vps_lectify" in output and "[mock]" in output
            assert "PrivateKey" not in output and PASSWORD not in output
            assert (
                execute(
                    parser().parse_args(["--config-dir", str(tmp_path), "audit"]),
                    client,
                )
                == 0
            )
            assert "actorUserId" in capsys.readouterr().out
        finally:
            client.close()
