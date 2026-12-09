from dataclasses import replace
import time
import pytest
from fastapi.testclient import TestClient
from platform_backend.app import create_app
from platform_backend.api.tests.test_identity import (
    setup,
    store,
    invite,
    enroll,
    login,
    PASSWORD,
)


def test_live_custom_role_changes_and_expired_session(setup):
    app, admin, repo, _ = setup
    body = {
        "key": "custom",
        "name": "Observer",
        "permissions": ["vps.read"],
        "scopeTypes": ["platform"],
    }
    role = admin.post("/api/v1/roles", json=body).json()
    token = invite(
        admin, memberships=[{"roleId": role["id"], "scope": {"type": "platform"}}]
    )
    with TestClient(app) as client:
        enroll(client, token)
        session = login(client)
        assert client.get("/api/v1/vps").status_code == 200
        agent = client.get('/api/v1/vps/vps_one/agent')
        assert agent.status_code == 200 and 'credential' not in agent.json()
        assert client.post('/api/v1/vps/vps_one/agent/restart',
            json={'version': '0.2.7'}, headers={'If-Match': '1', 'Idempotency-Key': 'read-only-agent-test'}).status_code == 403
        assert client.get("/api/v1/network").status_code == 403
        assert (
            admin.put(
                "/api/v1/roles/" + role["id"],
                json={**body, "permissions": ["network.read"]},
            ).status_code
            == 200
        )
        assert client.get("/api/v1/vps").status_code == 403
        assert client.get("/api/v1/network").status_code == 200
        with repo.transaction() as r:
            r.change("sessions", session["session"]["id"], expires_at=time.time() - 1)
        assert client.get("/api/v1/session").status_code == 401


def test_admin_reset_revoked_and_expired_invitations(setup):
    app, admin, repo, _ = setup
    token = invite(admin, email="alice@example.org")
    with TestClient(app) as client:
        result = enroll(client, token)
        assert result.status_code == 201
        user_id = result.json()["id"]
        login(client)
        invitation = admin.post(
            "/api/v1/invitations", json={"userId": user_id, "purpose": "reset"}
        ).json()
        assert client.get("/api/v1/session").status_code == 200
        replacement = invitation["url"].split("#token=")[1]
        assert enroll(client, replacement).status_code == 201
        assert client.get("/api/v1/session").status_code == 401
    revoked = invite(admin)
    record = repo.all("invitations")[-1]
    from platform_backend.modules.identity.passwords import token_hash

    record = repo.one("invitations", token_hash=token_hash(revoked))
    assert admin.delete("/api/v1/invitations/" + record["id"]).status_code == 204
    with TestClient(app) as client:
        assert (
            enroll(client, revoked, login="bob", email="bob@example.org").status_code
            == 422
        )
    expired = invite(admin)
    with repo.transaction() as records:
        record = records.one("invitations", token_hash=token_hash(expired))
        records.change("invitations", record["id"], expires_at=time.time() - 1)
    with TestClient(app) as client:
        assert (
            enroll(client, expired, login="bob", email="bob@example.org").status_code
            == 422
        )


def test_smtp_uses_configured_delivery_and_never_exposes_email_token(setup):
    app, admin, repo, settings = setup
    assert (
        admin.post(
            "/api/v1/invitations",
            json={"email": "alice@example.org", "delivery": "email"},
        ).status_code
        == 503
    )
    sent = []

    class Delivery:
        def send(self, email, url):
            sent.append((email, url))

    from platform_backend.modules.identity.service import IdentityService

    service = IdentityService(
        repo,
        replace(settings, smtp_host="smtp.test", smtp_sender="platform@example.org"),
        Delivery(),
    )
    from platform_backend.modules.identity.service import Principal

    result = service.accounts.invite(
        Principal("admin", True), email="alice@example.org", delivery="email"
    )
    assert result["url"] is None
    assert sent[0][0] == "alice@example.org"
    with TestClient(app) as client:
        response = enroll(client, sent[0][1].split("#token=")[1])
        assert response.status_code == 201
        assert response.json()["emailVerified"] is True


def test_authenticated_routes_fail_closed_and_cookie_is_secure_by_default(setup, store):
    app, admin, repo, settings = setup

    @app.get("/api/v1/unconfigured-action")
    def unconfigured():
        return {"unsafe": True}

    assert admin.get("/api/v1/unconfigured-action").status_code == 403
    secure = create_app(store, settings=replace(settings, secure_cookies=True))
    with TestClient(secure, base_url="https://testserver") as client:
        response = client.post(
            "/api/v1/auth/login", json={"login": "admin", "password": PASSWORD}
        )
        assert response.status_code == 200
        assert "secure" in response.headers["set-cookie"].lower()
        assert client.get("/api/v1/session").status_code == 200
