"""Invitation-only accounts, scoped authorization and session boundaries through HTTP."""

from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
import time
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert
from platform_backend.app import create_app
from platform_backend.modules.identity.passwords import password_hash, token_hash
from platform_backend.modules.vps.repository import hosts, set_host_projects
from platform_backend.api.tests.support import store

PASSWORD = "test-password-long-enough"


@pytest.fixture
def setup(store):
    settings = replace(
        store.config,
        secure_cookies=False,
        origins=frozenset({"http://testserver"}),
        telegram_bot_token="test-bot-token",
    )
    app = create_app(store, settings=settings)
    repo = app.state.identity.repository
    with repo.transaction() as records:
        records.add(
            "users",
            id="admin",
            email="admin@example.org",
            login="admin",
            name="Admin",
            password_hash=password_hash(PASSWORD),
            status="active",
            is_admin=True,
            email_verified=True,
            created_at=time.time(),
            revision=1,
        )
    with TestClient(app) as admin:
        response = admin.post(
            "/api/v1/auth/login", json={"login": "admin", "password": PASSWORD}
        )
        assert response.status_code == 200, response.text
        admin.headers["X-CSRF-Token"] = response.json()["session"]["csrfToken"]
        yield app, admin, repo, settings


def invite(admin, memberships=(), **extra):
    response = admin.post(
        "/api/v1/invitations", json={"memberships": list(memberships), **extra}
    )
    assert response.status_code == 201, response.text
    return response.json()["url"].split("#token=")[1]


def enroll(client, token, login="alice", email="alice@example.org"):
    return client.post(
        "/api/v1/auth/invitations/accept",
        json={
            "token": token,
            "password": PASSWORD,
            "name": "Alice",
            "login": login,
            "email": email,
        },
    )


def login(client, name="alice"):
    response = client.post(
        "/api/v1/auth/login", json={"login": name, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = response.json()["session"]["csrfToken"]
    return response.json()


def test_invitation_onboarding_has_no_public_signup_and_tokens_are_hashed(setup):
    app, admin, repo, _ = setup
    token = invite(admin, email="Alice@Example.org")
    with TestClient(app) as alice:
        assert (
            alice.post("/api/v1/users", json={"email": "x@example.org"}).status_code
            == 401
        )
        assert alice.post("/api/v1/auth/register", json={}).status_code == 404
        assert enroll(alice, token, email="wrong@example.org").status_code == 422
        result = enroll(alice, token)
        assert result.status_code == 201, result.text
        assert result.json()["login"] == "alice"
        assert enroll(alice, token).status_code == 422
        session = login(alice)
        assert session["user"]["status"] == "active"
        assert session["session"]["permissions"] == []
        assert alice.get("/api/v1/session").status_code == 200
        cookie = alice.cookies.get("platform_session")
        assert cookie not in str(repo.all("sessions"))
        assert token not in str(repo.all("invitations"))
        assert PASSWORD not in str(repo.all("users"))
        assert repo.one("sessions", token_hash=token_hash(cookie))
        assert alice.get("/api/v1/users").status_code == 403


def test_project_view_uses_server_bindings_and_revocation_is_immediate(setup, store):
    app, admin, repo, _ = setup
    with store.engine.begin() as c:
        row = store.host("vps_one")
        row.update(id="vps_two", name="two", mesh_ip="10.77.0.3")
        c.execute(insert(hosts).values(**row))
    set_host_projects(store, "vps_one", ["lectify"])
    grant = {
        "roleId": "role_vps_read",
        "scope": {"type": "project", "projectId": "lectify"},
    }
    token = invite(admin, memberships=[grant])
    with TestClient(app) as alice:
        assert enroll(alice, token).status_code == 201
        result = login(alice)
        assert result["session"]["permissions"] == []
        assert result["scopedPermissions"][0]["projectId"] == "lectify"
        response = alice.get("/api/v1/vps")
        assert response.status_code == 200, response.text
        assert [v["id"] for v in response.json()["data"]] == ["vps_one"]
        host_response = alice.get("/api/v1/vps/vps_one")
        assert host_response.status_code == 200
        assert host_response.json()["entities"]["vps"]["vps_one"]["allowedActions"] == [
            "vps.read"
        ]
        assert alice.get("/api/v1/vps/vps_two?projectId=lectify").status_code == 403
        assert alice.get("/api/v1/vps/vps_one/configuration").status_code == 403
        assert (
            alice.post(
                "/api/v1/vps/vps_one/commands",
                json={"argv": ["true"]},
                headers={"Idempotency-Key": "no"},
            ).status_code
            == 403
        )
        assert (
            alice.put(
                "/api/v1/vps/vps_two/project-bindings", json={"projectIds": ["lectify"]}
            ).status_code
            == 403
        )
        membership = repo.all("memberships", user_id=result["user"]["id"])[0]
        assert (
            admin.delete("/api/v1/memberships/" + membership["id"]).status_code == 204
        )
        assert alice.get("/api/v1/vps/vps_one").status_code == 403


def test_csrf_origin_cookie_flags_logout_and_disable(setup):
    app, admin, repo, _ = setup
    token = invite(admin)
    with TestClient(app) as alice:
        assert enroll(alice, token).status_code == 201
        session = login(alice)
        alice.headers.pop("X-CSRF-Token")
        assert alice.delete("/api/v1/session").status_code == 403
        alice.headers["X-CSRF-Token"] = session["session"]["csrfToken"]
        assert (
            alice.delete(
                "/api/v1/session", headers={"Origin": "https://evil.example"}
            ).status_code
            == 403
        )
        assert (
            admin.patch(
                "/api/v1/users/" + session["user"]["id"], json={"status": "disabled"}
            ).status_code
            == 200
        )
        assert alice.get("/api/v1/session").status_code == 401
        assert (
            alice.post(
                "/api/v1/auth/login", json={"login": "alice", "password": PASSWORD}
            ).status_code
            == 401
        )
    cookie_response = admin.post(
        "/api/v1/auth/login", json={"login": "admin", "password": PASSWORD}
    )
    assert "httponly" in cookie_response.headers["set-cookie"].lower()
    assert "samesite=lax" in cookie_response.headers["set-cookie"].lower()
    admin.headers["X-CSRF-Token"] = cookie_response.json()["session"]["csrfToken"]
    assert admin.delete("/api/v1/session").status_code == 204
    assert admin.get("/api/v1/session").status_code == 401


def test_invitation_is_consumed_once_across_replicas(setup, store):
    _, admin, repo, settings = setup
    token = invite(admin)
    replicas = [
        create_app(store, settings=settings),
        create_app(store, settings=settings),
    ]

    def accept(index):
        with TestClient(replicas[index]) as client:
            return enroll(client, token).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(accept, range(2)))
    assert sorted(results) == [201, 422]
    assert len(repo.all("users")) == 2
    with TestClient(replicas[0]) as client:
        login(client)
        with TestClient(replicas[1], cookies=dict(client.cookies)) as other:
            assert other.get("/api/v1/session").status_code == 200


def test_role_scope_validation_and_last_admin_protection(setup):
    _, admin, _, _ = setup
    assert (
        admin.post(
            "/api/v1/roles",
            json={
                "key": "unsafe",
                "name": "Unsafe",
                "permissions": ["vps.command"],
                "scopeTypes": ["project"],
            },
        ).status_code
        == 422
    )
    assert (
        admin.post(
            "/api/v1/roles",
            json={
                "key": "unsafe",
                "name": "Unsafe",
                "permissions": ["unknown"],
                "scopeTypes": ["platform"],
            },
        ).status_code
        == 422
    )
    assert (
        admin.patch("/api/v1/users/admin", json={"status": "disabled"}).status_code
        == 409
    )
    assert admin.delete("/api/v1/roles/role_administrator").status_code == 409
    assert (
        admin.put(
            "/api/v1/roles/role_administrator",
            json={
                "key": "admin",
                "name": "Changed",
                "permissions": ["vps.read"],
                "scopeTypes": ["platform"],
            },
        ).status_code
        == 409
    )


def test_rate_limit_and_generic_login_errors(setup):
    app, _, _, _ = setup
    with TestClient(app) as client:
        for _ in range(8):
            response = client.post(
                "/api/v1/auth/login", json={"login": "missing", "password": "wrong"}
            )
            assert response.status_code == 401
            assert response.json()["error"]["message"] == "Invalid credentials"
        assert (
            client.post(
                "/api/v1/auth/login", json={"login": "missing", "password": "wrong"}
            ).status_code
            == 429
        )


def test_telegram_requires_valid_signature_and_cannot_be_replayed(setup):
    app, admin, _, settings = setup
    token = invite(admin)
    data = {
        "id": 1234,
        "first_name": "Alice",
        "username": "alice_telegram",
        "auth_date": int(time.time()),
    }
    message = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    signature = hmac.new(
        hashlib.sha256(settings.telegram_bot_token.encode()).digest(),
        message.encode(),
        hashlib.sha256,
    ).hexdigest()
    with TestClient(app) as alice:
        enroll(alice, token)
        login(alice)
        assert (
            alice.post(
                "/api/v1/me/telegram",
                json={
                    "currentPassword": PASSWORD,
                    "telegram": {**data, "hash": "0" * 64},
                },
            ).status_code
            == 422
        )
        body = {"currentPassword": PASSWORD, "telegram": {**data, "hash": signature}}
        response = alice.post("/api/v1/me/telegram", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["telegram"]["id"] == "1234"
        assert alice.post("/api/v1/me/telegram", json=body).status_code == 409
        assert (
            alice.request(
                "DELETE", "/api/v1/me/telegram", json={"currentPassword": PASSWORD}
            ).status_code
            == 200
        )


def test_password_change_revokes_all_sessions(setup):
    app, admin, _, _ = setup
    token = invite(admin)
    with TestClient(app) as alice:
        enroll(alice, token)
        login(alice)
        response = alice.post(
            "/api/v1/me/password",
            json={
                "currentPassword": PASSWORD,
                "newPassword": "a-different-long-password",
            },
        )
        assert response.status_code == 204, response.text
        assert alice.get("/api/v1/session").status_code == 401
        assert (
            alice.post(
                "/api/v1/auth/login", json={"login": "alice", "password": PASSWORD}
            ).status_code
            == 401
        )
        assert (
            alice.post(
                "/api/v1/auth/login",
                json={"login": "alice", "password": "a-different-long-password"},
            ).status_code
            == 200
        )


def test_control_api_never_registers_mock_routes(setup):
    _, admin, _, _ = setup
    assert admin.post("/api/v1/deployments", json={}).status_code == 405
    assert admin.get("/api/v1/projects").status_code == 200
    assert admin.get("/api/v1/projects").json() == []
    assert admin.get("/api/v1/metrics?targetType=application").status_code == 422
