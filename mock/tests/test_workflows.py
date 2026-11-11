"""Browser workflows over current HTTP handlers with synthetic infrastructure."""

import sys

import pytest
from fastapi.testclient import TestClient

from mock.app import create_app
from mock.runtime import PASSWORD


@pytest.fixture(autouse=True)
def no_real_infrastructure(monkeypatch):
    import socket
    import subprocess

    def forbidden(*args, **kwargs):
        raise AssertionError("Standalone mock attempted real infrastructure IO")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)


@pytest.fixture
def app():
    result = create_app(delay=0)
    yield result


@pytest.fixture
def admin(app):
    with TestClient(app) as client:
        login(client, "admin")
        yield client


def login(client, name):
    response = client.post(
        "/api/v1/auth/login", json={"login": name, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = response.json()["session"]["csrfToken"]
    return response.json()


def wait(client, response):
    assert response.status_code == 202, response.text
    identity = response.json()["data"]["id"]
    statuses = []
    for _ in range(5):
        operation = client.get("/api/v1/operations/" + identity).json()["entities"][
            "operations"
        ][identity]
        statuses.append(operation["status"])
        if operation["status"] not in ("queued", "running"):
            return operation, statuses
    pytest.fail("Mock operation failed to finish")


def test_login_csrf_logout_and_scoped_viewer(app, admin):
    assert admin.get("/api/v1/bootstrap").json()["user"]["login"] == "admin"
    assert admin.get("/api/v1/users").status_code == 200
    with TestClient(app) as viewer:
        bootstrap = login(viewer, "viewer")
        assert bootstrap["scopedPermissions"]
        response = viewer.get("/api/v1/vps")
        assert [v["id"] for v in response.json()["data"]] == ["vps_lectify"]
        assert viewer.get("/api/v1/vps/vps_hub").status_code == 403
        assert viewer.get("/api/v1/vps/vps_lectify/metrics").status_code == 200
        viewer.headers.pop("X-CSRF-Token")
        assert viewer.delete("/api/v1/session").status_code == 403
        viewer.headers["X-CSRF-Token"] = bootstrap["session"]["csrfToken"]
        assert viewer.delete("/api/v1/session").status_code == 204
        assert viewer.get("/api/v1/session").status_code == 401


def test_users_roles_invitation_link_and_email(app, admin):
    role = admin.post(
        "/api/v1/roles",
        json={
            "key": "db-reader",
            "name": "DB Reader",
            "permissions": ["data.read"],
            "scopeTypes": ["project"],
        },
    )
    assert role.status_code == 201, role.text
    user = admin.post(
        "/api/v1/users", json={"email": "new@example.test", "name": "New"}
    )
    assert user.status_code == 201
    invitation = admin.post(
        "/api/v1/invitations",
        json={
            "userId": user.json()["id"],
            "memberships": [
                {
                    "roleId": role.json()["id"],
                    "scope": {"type": "project", "projectId": "lectify"},
                }
            ],
        },
    )
    assert invitation.status_code == 201, invitation.text
    token = invitation.json()["url"].split("#token=")[1]
    with TestClient(app) as recipient:
        payload = {
            "token": token,
            "password": PASSWORD,
            "name": "New",
            "login": "new",
            "email": "new@example.test",
        }
        assert (
            recipient.post("/api/v1/auth/invitations/accept", json=payload).status_code
            == 201
        )
        session = login(recipient, "new")
        assert session["scopedPermissions"][0]["permissions"] == ["data.read"]
        assert (
            recipient.post("/api/v1/auth/invitations/accept", json=payload).status_code
            == 422
        )
    email = admin.post(
        "/api/v1/invitations", json={"email": "email@example.test", "delivery": "email"}
    )
    assert email.status_code == 201 and email.json()["url"] is None
    assert (
        admin.get("/__mock__/inbox").json()["messages"][-1]["email"]
        == "email@example.test"
    )


def test_vps_creation_observation_metrics_configuration_and_optimistic_revision(admin):
    response = admin.post(
        "/api/v1/vps",
        headers={"Idempotency-Key": "new-vps"},
        json={
            "name": "new-vps",
            "ssh": {"host": "203.0.113.99", "password": "never-used-on-a-server"},
            "labels": {"purpose": "demo"},
        },
    )
    operation, statuses = wait(admin, response)
    assert operation["status"] == "succeeded" and "running" in statuses
    host_id = operation["target"]["id"]
    host = admin.get("/api/v1/vps/" + host_id).json()["entities"]["vps"][host_id]
    assert host["preparationState"] == "ready"
    assert (
        admin.patch(
            "/api/v1/vps/" + host_id,
            headers={"If-Match": '"999"'},
            json={"maintenance": True},
        ).status_code
        == 412
    )
    changed = admin.patch(
        "/api/v1/vps/" + host_id,
        headers={"If-Match": '"' + str(host["revision"]) + '"'},
        json={"maintenance": True},
    )
    assert changed.status_code == 200
    config = admin.get("/api/v1/vps/" + host_id + "/configuration").json()
    body = {key: config["desired"]["spec"][key] for key in ("packages", "ingress")}
    body["terminalEnabled"] = False
    operation, _ = wait(
        admin,
        admin.put(
            "/api/v1/vps/" + host_id + "/configuration",
            headers={
                "If-Match": '"' + str(config["revision"]) + '"',
                "Idempotency-Key": "config",
            },
            json=body,
        ),
    )
    assert operation["status"] == "succeeded"
    assert (
        admin.get("/api/v1/vps/" + host_id + "/configuration").json()["desired"][
            "spec"
        ]["agent"]["terminalEnabled"]
        is False
    )
    operation, _ = wait(
        admin,
        admin.post(
            "/api/v1/vps/" + host_id + "/observations",
            headers={"Idempotency-Key": "observe"},
            json={},
        ),
    )
    assert operation["status"] == "succeeded"
    assert admin.get("/api/v1/vps/" + host_id + "/metrics").status_code == 200


def test_commands_failures_cancellation_and_logs_never_execute_processes(
    admin, tmp_path, monkeypatch
):
    import socket
    import subprocess

    def forbidden(*args, **kwargs):
        pytest.fail("Mock attempted real infrastructure IO")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    sentinel = tmp_path / "not-created"
    argv = [
        sys.executable,
        "-c",
        f'from pathlib import Path; Path({str(sentinel)!r}).write_text("unsafe")',
    ]
    response = admin.post(
        "/api/v1/vps/vps_lectify/commands",
        headers={"Idempotency-Key": "command"},
        json={"argv": argv},
    )
    operation, _ = wait(admin, response)
    assert operation["status"] == "succeeded" and not sentinel.exists()
    logs = admin.get("/api/v1/operations/" + operation["id"] + "/logs").json()
    assert logs["source"] == "agent-command" and "[mock]" in logs["data"]
    failed, _ = wait(
        admin,
        admin.post(
            "/api/v1/vps/vps_lectify/commands",
            headers={"Idempotency-Key": "fail"},
            json={"argv": ["mock-fail"]},
        ),
    )
    assert failed["status"] == "failed"
    response = admin.post(
        "/api/v1/vps/vps_lectify/commands",
        headers={"Idempotency-Key": "cancel"},
        json={"argv": ["sleep", "10"]},
    )
    identity = response.json()["data"]["id"]
    assert (
        admin.post("/api/v1/operations/" + identity + "/cancel", json={}).status_code
        == 200
    )
    assert (
        admin.get("/api/v1/operations/" + identity).json()["entities"]["operations"][
            identity
        ]["status"]
        == "cancelled"
    )


def test_ssh_challenge_and_agent_lifecycle(admin):
    op, _ = wait(
        admin,
        admin.post(
            "/api/v1/vps/vps_lectify/connection-checks",
            headers={"Idempotency-Key": "ssh"},
            json={},
        ),
    )
    result = op["result"]
    assert (
        admin.post(
            "/api/v1/vps/vps_lectify/host-key-confirmations",
            json={
                "challengeId": result["challengeId"],
                "fingerprint": result["presentedFingerprint"],
            },
        ).status_code
        == 200
    )
    for action in (
        "check",
        "restart",
        "rotate-credential",
        "upgrade",
        "revoke",
        "re-enroll",
    ):
        agent = admin.get("/api/v1/vps/vps_lectify/agent").json()
        operation, _ = wait(
            admin,
            admin.post(
                "/api/v1/vps/vps_lectify/agent/" + action,
                headers={
                    "If-Match": '"' + str(agent["revision"]) + '"',
                    "Idempotency-Key": "agent-" + action,
                },
                json={"version": "0.2.0"},
            ),
        )
        assert operation["status"] == "succeeded", operation


def test_detach_preview_confirm_and_metadata(admin):
    from mock.tests.test_data_infrastructure import post
    from mock.tests.test_data_infrastructure import wait as wait_data

    # Ready demo clusters and backup destinations protect their VPS from detach.
    assert (
        admin.post("/api/v1/vps/vps_lectify/detach-plans", json={}).status_code == 409
    )
    clusters = [
        c
        for c in admin.get("/api/v1/data-clusters").json()
        if c["name"].startswith("Demo ")
    ]
    for cluster in clusters:
        path = "/api/v1/data-clusters/" + cluster["id"]
        policy = admin.get(path + "/backup-policy").json()[0]
        response = admin.put(
            path + "/backup-policy",
            json={
                **{k: policy[k] for k in ("hour", "timezone", "keepLast", "targetIds")},
                "enabled": False,
            },
        )
        assert response.status_code == 200, response.text
        for backup in admin.get(path + "/backups").json():
            for target_id in backup["copies"]:
                response = admin.request(
                    "DELETE",
                    "/api/v1/backups/" + backup["id"] + "/copies",
                    json={"targetId": target_id, "allowLast": True},
                    headers={"Idempotency-Key": "cleanup-" + target_id + backup["id"]},
                )
                assert response.status_code == 202, response.text
                wait_data(admin, response.json())
    for target in admin.get("/api/v1/backup-targets").json():
        response = admin.delete(
            "/api/v1/backup-targets/" + target["id"],
            headers={"If-Match": str(target["revision"])},
        )
        assert response.status_code == 200, response.text
    for cluster in clusters:
        path = "/data-clusters/" + cluster["id"]
        current = admin.get("/api/v1" + path).json()
        wait_data(
            admin,
            post(
                admin,
                path + "/decommission",
                {"confirmName": current["name"], "deleteData": True},
                revision=current["revision"],
            ),
        )
    assert admin.get("/api/v1/vps/vps_lectify/routes").json()["routes"]
    assert (
        admin.put(
            "/api/v1/vps/vps_lectify/project-bindings",
            json={"projectIds": ["lectify", "demo"]},
        ).status_code
        == 200
    )
    response = admin.post("/api/v1/vps/vps_lectify/detach-plans", json={})
    assert response.status_code == 200, response.text
    operation, _ = wait(
        admin,
        admin.post(
            "/api/v1/vps/vps_lectify/detach",
            headers={"Idempotency-Key": "detach"},
            json={
                "planId": response.json()["planId"],
                "instanceDisposition": "retain",
                "confirmName": "lectify-apps",
            },
        ),
    )
    assert operation["status"] == "succeeded"
    host = admin.get("/api/v1/vps/vps_lectify").json()["entities"]["vps"]["vps_lectify"]
    assert host["preparationState"] == "unprepared" and host["allowedActions"] == [
        "vps.read"
    ]


def test_terminal_uses_current_grant_and_frame_contract(admin):
    response = admin.post(
        "/api/v1/terminal-sessions",
        json={"vpsId": "vps_lectify", "columns": 80, "rows": 24},
    )
    assert response.status_code == 201, response.text
    value = response.json()
    identity = value["data"]["id"]
    with admin.websocket_connect(
        "/api/v1/terminal-sessions/" + identity + "/stream",
        headers={"Origin": "http://localhost:8080"},
    ) as stream:
        stream.send_json({"type": "authenticate", "token": value["connectToken"]})
        assert stream.receive_json() == {"type": "ready", "sessionId": identity}
        assert "[mock]" in stream.receive_json()["data"]
        stream.send_json({"type": "input", "data": "hello"})
        assert stream.receive_json() == {"type": "output", "data": "hello"}
    assert (
        admin.get("/api/v1/terminal-sessions/" + identity).json()["entities"][
            "terminalSessions"
        ][identity]["status"]
        == "closed"
    )
