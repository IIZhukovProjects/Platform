import json

import anyio
import httpx
import pytest

pytest.importorskip("mcp")
from mcp.shared.memory import create_connected_server_and_client_session
from platform_cli import mcp_server
from platform_cli.client import Client, private_write


def test_mcp_uses_session_and_returns_only_oidc_secret_reference(tmp_path, monkeypatch):
    requests = []
    secret_value = "test-plaintext-secret"

    def respond(request):
        requests.append(request)
        if request.url.path == "/api/v1/oidc/clients":
            if request.headers["Cookie"] == "platform_session=expired":
                return httpx.Response(401, json={"error": {"message": "Expired"}})
            return httpx.Response(
                201,
                json={
                    "id": "portfolio-prod",
                    "redirect_uri": "https://portfolio.test/",
                    "admins_only": True,
                    "secret_id": "sec_oidc",
                    "client_secret": secret_value,
                },
            )
        return httpx.Response(404)

    def client(state):
        return Client(state, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(mcp_server, "Client", client)
    credentials = tmp_path / "agent" / "credentials.json"
    state = {"url": "https://platform.test", "session": "expired", "csrf": "csrf"}

    async def run():
        arguments = {
            "client_id": "portfolio-prod",
            "redirect_uri": "https://portfolio.test/",
            "admins_only": True,
        }
        server = mcp_server.create_server(credentials)
        async with create_connected_server_and_client_session(server) as session:
            tool_names = {tool.name for tool in (await session.list_tools()).tools}
            assert {"whoami", "register_oidc_client", "apply_deployment"} <= tool_names
            assert "reveal_secret" not in tool_names

            missing = await session.call_tool("register_oidc_client", arguments)
            assert missing.isError and "login --url" in missing.content[0].text
            assert not requests

            private_write(credentials, json.dumps(state))
            failure = await session.call_tool("register_oidc_client", arguments)
            assert failure.isError and "session expired" in failure.content[0].text

            private_write(credentials, json.dumps({**state, "session": "active"}))
            created = await session.call_tool("register_oidc_client", arguments)
            assert not created.isError
            assert "sec_oidc" in created.content[0].text
            assert secret_value not in created.model_dump_json()
            assert requests[-1].headers["Cookie"] == "platform_session=active"
            assert requests[-1].headers["X-CSRF-Token"] == "csrf"
            assert "Authorization" not in requests[-1].headers
            assert json.loads(requests[-1].content) == arguments

            invalid = await session.call_tool(
                "list_applications", {"project_id": "../secrets"}
            )
            assert invalid.isError
            assert len(requests) == 2

    anyio.run(run)


def test_bind_secret_requires_complete_metadata_before_replacing_rules(
    tmp_path, monkeypatch
):
    requests = []
    binding = {
        "projectId": "existing",
        "applicationId": None,
        "environmentId": None,
        "serviceId": None,
    }
    secret = {"id": "sec_example", "revision": 3, "bindings": [binding]}
    permissions = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/api/v1/session":
            return httpx.Response(200, json={"session": {"permissions": permissions}})
        if request.method == "GET":
            return httpx.Response(200, json=secret)
        updated = json.loads(request.content)
        assert request.headers["If-Match"] == "3"
        assert updated["bindings"] == [binding, {**binding, "projectId": "another"}]
        return httpx.Response(200, json={**secret, **updated, "revision": 4})

    monkeypatch.setattr(
        mcp_server,
        "Client",
        lambda state: Client(state, transport=httpx.MockTransport(respond)),
    )
    credentials = tmp_path / "agent" / "credentials.json"
    private_write(
        credentials,
        json.dumps(
            {"url": "https://platform.test", "session": "active", "csrf": "csrf"}
        ),
    )

    async def run():
        server = mcp_server.create_server(credentials)
        arguments = {"secret_id": "sec_example", "project_id": "another"}
        async with create_connected_server_and_client_session(server) as session:
            rejected = await session.call_tool("bind_secret", arguments)
            assert rejected.isError and "secret.read" in rejected.content[0].text
            assert all(request.method == "GET" for request in requests)

            permissions.append("secret.read")
            updated = await session.call_tool("bind_secret", arguments)
            assert not updated.isError
            assert requests[-1].method == "PATCH"

    anyio.run(run)


def test_delivery_configuration_auto_without_ids_and_manual_compatibility(
    tmp_path, monkeypatch
):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"saved": True})

    monkeypatch.setattr(
        mcp_server,
        "Client",
        lambda state: Client(state, transport=httpx.MockTransport(respond)),
    )
    credentials = tmp_path / "credentials.json"
    private_write(
        credentials,
        json.dumps(
            {"url": "https://platform.test", "session": "active", "csrf": "csrf"}
        ),
    )

    async def run():
        async with create_connected_server_and_client_session(
            mcp_server.create_server(credentials)
        ) as session:
            tool = next(
                t
                for t in (await session.list_tools()).tools
                if t.name == "configure_delivery"
            )
            assert "hosts" not in tool.inputSchema.get("required", [])
            arguments = dict(
                application_id="app_one", environment_id="env_one", expected_revision=0
            )
            result = await session.call_tool("configure_delivery", arguments)
            assert not result.isError
            assert requests[-1]["configuration"]["hosts"] == []
            assert requests[-1]["configuration"]["placementMode"] == "auto"
            result = await session.call_tool(
                "configure_delivery", {**arguments, "hosts": ["vps_one"]}
            )
            assert not result.isError
            assert requests[-1]["configuration"]["hosts"] == ["vps_one"]
            assert requests[-1]["configuration"]["placementMode"] == "manual"

    anyio.run(run)


def test_operation_view_keeps_explicit_step_diagnostics_without_execution_payloads():
    operation = {
        "id": "build_one",
        "status": "failed",
        "request": {"environment": {"TOKEN": "must-not-leak"}},
        "error": {"code": "FAILED", "message": "Build failed", "retryable": False},
        "steps": [
            {
                "stepId": "step_one",
                "name": "tests",
                "status": "failed",
                "exitCode": 2,
                "log": {
                    "available": True,
                    "bytes": 12,
                    "truncated": False,
                    "redacted": True,
                },
                "error": {
                    "code": "PROCESS_FAILED",
                    "message": "Tests failed",
                    "retryable": False,
                },
                "result": {"token": "must-not-leak"},
                "request": {"secret": "must-not-leak"},
            }
        ],
        "result": {"releaseId": "release_one", "environment": "must-not-leak"},
    }
    value = mcp_server.operation_view(operation)
    assert "must-not-leak" not in json.dumps(value)
    assert value["steps"][0]["exitCode"] == 2
    assert value["steps"][0]["log"]["available"] is True
    assert value["result"] == {"releaseId": "release_one"}


def test_mcp_step_logs_uses_scoped_path_cursor_and_bounded_limit(tmp_path, monkeypatch):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "stepId": "step_one",
                "items": [{"sequence": 0, "stream": "stderr", "text": "safe failure"}],
                "nextCursor": None,
                "hasMore": False,
                "truncated": False,
                "complete": True,
            },
        )

    monkeypatch.setattr(
        mcp_server,
        "Client",
        lambda state: Client(state, transport=httpx.MockTransport(respond)),
    )
    credentials = tmp_path / "credentials.json"
    private_write(
        credentials,
        json.dumps(
            {"url": "https://platform.test", "session": "active", "csrf": "csrf"}
        ),
    )

    async def run():
        async with create_connected_server_and_client_session(
            mcp_server.create_server(credentials)
        ) as session:
            args = dict(
                application_id="app_one",
                operation_id="build_one",
                step_id="step_one",
                cursor="opaque+/=",
                limit=1024,
            )
            result = await session.call_tool("get_delivery_step_logs", args)
            assert not result.isError and "safe failure" in result.content[0].text
            assert (
                requests[-1].url.path
                == "/api/v1/applications/app_one/delivery/operations/build_one/steps/step_one/logs"
            )
            assert requests[-1].url.params["cursor"] == "opaque+/="
            assert requests[-1].url.params["limit"] == "1024"
            result = await session.call_tool(
                "get_delivery_step_logs", {**args, "limit": 65537}
            )
            assert result.isError and len(requests) == 1

    anyio.run(run)
