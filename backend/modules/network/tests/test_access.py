"""Real identity sessions, scoped VPS API, leases and audit over synthetic agents."""

import base64
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient
from platform_backend.common.errors import DomainError
from platform_backend.modules.network.repository import audit, devices, gateway
from platform_backend.modules.vps.schema import initialize, versions
from platform_backend.modules.vps.service import authorize_queued_command
from sqlalchemy import delete

from mock.app import create_app
from mock.runtime import PASSWORD


def key():
    return base64.b64encode(
        X25519PrivateKey.generate()
        .public_key()
        .public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode()


def login(client, user="admin"):
    response = client.post(
        "/api/v1/auth/login", json={"login": user, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = response.json()["session"]["csrfToken"]
    return response.json()


def connect(client):
    response = client.post(
        "/api/v1/me/vpn/devices", json={"name": "Laptop", "publicKey": key()}
    )
    assert response.status_code == 201, response.text
    return response.json()


def grant_vpn(admin, viewer):
    role = admin.post(
        "/api/v1/roles",
        json={
            "key": "vpn-client",
            "name": "VPN",
            "permissions": ["network.vpn.connect"],
            "scopeTypes": ["platform"],
        },
    ).json()
    result = admin.post(
        "/api/v1/memberships",
        json={
            "userId": viewer["user"]["id"],
            "roleId": role["id"],
            "scope": {"type": "platform"},
        },
    )
    assert result.status_code == 201, result.text
    return result.json()


def test_devices_require_user_permission_and_do_not_return_private_keys():
    app = create_app(delay=0)
    with TestClient(app) as admin, TestClient(app) as viewer:
        login(admin)
        user = login(viewer, "viewer")
        denied = viewer.post(
            "/api/v1/me/vpn/devices", json={"name": "Laptop", "publicKey": key()}
        )
        assert denied.status_code == 403
        membership = grant_vpn(admin, user)
        info = connect(viewer)
        assert info["allowedIps"] == ["10.78.0.1/32"]
        assert info["device"]["userId"] == user["user"]["id"]
        assert "privateKey" not in str(info)
        assert len(app.state.network_access.active_peers()) == 1
        assert (
            admin.delete("/api/v1/memberships/" + membership["id"]).status_code == 204
        )
        assert app.state.network_access.active_peers() == []
        assert (
            viewer.delete("/api/v1/me/vpn/devices/" + info["device"]["id"]).status_code
            == 204
        )


def test_cli_source_vps_access_and_denials_are_audited():
    app = create_app(delay=0)
    # First assigned device address is .2; this is ASGI's socket peer, not a header.
    with (
        TestClient(app, client=("10.78.0.2", 50000)) as admin,
        TestClient(app, client=("10.78.0.2", 50001)) as viewer,
    ):
        login(admin)
        user = login(viewer, "viewer")
        grant_vpn(admin, user)
        info = connect(viewer)
        viewer.headers["X-Platform-Device-Id"] = info["device"]["id"]
        assert viewer.get("/api/v1/vps/vps_lectify").status_code == 200
        assert viewer.get("/api/v1/vps/vps_hub").status_code == 403
        assert (
            viewer.post(
                "/api/v1/vps/vps_lectify/commands",
                json={"argv": ["id"]},
                headers={"Idempotency-Key": "denied-command"},
            ).status_code
            == 403
        )
        events = viewer.get("/api/v1/me/vpn/audit-events").json()
        assert any(
            e["status"] == 403
            and e["targetId"] == "vps_hub"
            and e["deviceId"] == info["device"]["id"]
            for e in events
        )
        assert all(e["actorUserId"] == user["user"]["id"] for e in events)
        assert viewer.get("/api/v1/vpn/audit-events").status_code == 403
        viewer.headers["X-Forwarded-For"] = "10.78.0.99"
        # The caller cannot impersonate a different IP through forwarded headers.
        assert viewer.get("/api/v1/vps/vps_lectify").status_code == 200
        with TestClient(app, client=("203.0.113.1", 50002)) as outside:
            outside.cookies.update(viewer.cookies)
            outside.headers.update(viewer.headers)
            outside.headers["X-Forwarded-For"] = "10.78.0.2"
            assert outside.get("/api/v1/vps/vps_lectify").status_code == 403
        assert viewer.delete("/api/v1/session").status_code == 204
        assert app.state.network_access.active_peers() == []


def test_command_has_author_and_revoked_session_cannot_execute():
    app = create_app(delay=0)
    with TestClient(app, client=("10.78.0.2", 50000)) as client:
        user = login(client)
        info = connect(client)
        client.headers["X-Platform-Device-Id"] = info["device"]["id"]
        response = client.post(
            "/api/v1/vps/vps_lectify/commands",
            json={"argv": ["echo", "secret-output-not-in-audit"]},
            headers={"Idempotency-Key": "command"},
        )
        assert response.status_code == 202, response.text
        id = response.json()["data"]["id"]
        assert (
            response.json()["entities"]["operations"][id]["requestedByUserId"]
            == user["user"]["id"]
        )
        job = app.state.control.get_job(id)
        assert job["actor_user_id"] == user["user"]["id"]
        assert job["actor_session_id"] == user["session"]["id"]
        authorize_queued_command(app.state.control, job)
        events = app.state.network_access.audit_events(
            app.state.identity.repository.principal(user["user"]["id"])
        )
        event = next(e for e in events if e.operationId == id)
        assert event.status == 202 and event.actorUserId == user["user"]["id"]
        assert "secret-output-not-in-audit" not in str(events)
        assert client.delete("/api/v1/session").status_code == 204
        with pytest.raises(DomainError):
            authorize_queued_command(app.state.control, job)


def test_revoked_devices_ownership_expiration_and_disabled_account():
    app = create_app(delay=0)
    with TestClient(app) as admin, TestClient(app) as viewer:
        login(admin)
        user = login(viewer, "viewer")
        grant_vpn(admin, user)
        info = connect(viewer)
        assert viewer.delete("/api/v1/me/vpn/devices/not-owned").status_code == 404
        network = app.state.network_access
        with network.repository.transaction() as records:
            row = records.all()[0]
            records.save({**row, "expires_at": time.time() - 1})
        assert network.active_peers() == []
        new = viewer.post(
            "/api/v1/me/vpn/devices",
            json={"name": "Again", "publicKey": info["device"]["publicKey"]},
        )
        assert new.status_code == 201 and new.json()["device"]["id"] == row["id"]
        result = admin.patch(
            "/api/v1/users/" + user["user"]["id"], json={"status": "disabled"}
        )
        assert result.status_code == 200
        assert network.active_peers() == []


def test_upgrade_v10_adds_network_tables_and_actor_columns():
    app = create_app(delay=0)
    store = app.state.control
    with store.engine.connect() as c:
        original_jobs=c.exec_driver_sql("SELECT id FROM control_jobs ORDER BY id").scalars().all()
    with store.engine.begin() as c:
        for table in (devices, gateway, audit):
            table.drop(c)
        c.execute(delete(versions).where(versions.c.version == 11))
        c.exec_driver_sql("ALTER TABLE control_jobs DROP COLUMN actor_user_id")
        c.exec_driver_sql("ALTER TABLE control_jobs DROP COLUMN actor_session_id")
    initialize(store.engine)
    with store.engine.connect() as c:
        assert (
            c.exec_driver_sql(
                "SELECT id,actor_user_id,actor_session_id FROM control_jobs ORDER BY id"
            ).all()
            == [(ident,None,None) for ident in original_jobs]
        )
        assert c.exec_driver_sql("SELECT id FROM network_devices").all() == []
    store.engine.dispose()
    app.state.mock_runtime.directory.cleanup()


def test_invalid_vpn_configuration_rejected():
    from platform_backend.settings import Settings

    for env in (
        {"PLATFORM_VPN_CIDR": "10.77.0.0/24", "PLATFORM_VPN_ADDRESS": "10.77.0.1"},
        {"PLATFORM_VPN_ENDPOINT": "x\nPostUp=bad:51821"},
        {"PLATFORM_VPN_LEASE_SECONDS": "0"},
    ):
        with pytest.raises(ValueError):
            Settings.load(env)


def test_platform_command_role_still_requires_access_to_target_vps():
    app = create_app(delay=0)
    with TestClient(app) as admin, TestClient(app) as operator:
        login(admin)
        user = login(operator, "viewer")
        role = admin.post(
            "/api/v1/roles",
            json={
                "key": "vps-command-test",
                "name": "Commands",
                "permissions": ["vps.command"],
                "scopeTypes": ["platform"],
            },
        ).json()
        response = admin.post(
            "/api/v1/memberships",
            json={
                "userId": user["user"]["id"],
                "roleId": role["id"],
                "scope": {"type": "platform"},
            },
        )
        assert response.status_code == 201, response.text
        body = {"argv": ["id"]}
        response = operator.post(
            "/api/v1/vps/vps_lectify/commands",
            json=body,
            headers={"Idempotency-Key": "allowed"},
        )
        assert response.status_code == 202, response.text
        job = app.state.control.get_job(response.json()["data"]["id"])
        authorize_queued_command(app.state.control, job)
        assert (
            operator.post(
                "/api/v1/vps/vps_hub/commands",
                json=body,
                headers={"Idempotency-Key": "not-allowed"},
            ).status_code
            == 403
        )
        # Remove the operator's original project read grant, keeping platform command.
        memberships = admin.get(
            "/api/v1/memberships", params={"userId": user["user"]["id"]}
        ).json()
        project = next(m for m in memberships if m["roleId"] == "role_vps_read")
        assert admin.delete("/api/v1/memberships/" + project["id"]).status_code == 204
        with pytest.raises(DomainError):
            authorize_queued_command(app.state.control, job)
