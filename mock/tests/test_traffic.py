import socket
import subprocess

from fastapi.testclient import TestClient

from mock.app import create_app
from mock.runtime import PASSWORD


def test_public_proxy_mock_and_permissions(monkeypatch):
    def forbidden(*a, **kw):
        raise AssertionError("Mock attempted infrastructure access")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    app = create_app(delay=0)
    with TestClient(app) as api:
        login = api.post(
            "/api/v1/auth/login", json={"login": "admin", "password": PASSWORD}
        )
        api.headers["X-CSRF-Token"] = login.json()["session"]["csrfToken"]
        response = api.post(
            "/api/v1/traffic/pools",
            json={
                "name": "public",
                "acmeEmail": "admin@example.com",
                "nodes": [{"vpsId": "vps_hub", "bindAddress": "192.0.2.10"}],
            },
        )
        assert response.status_code == 201, response.text
        url = "/api/v1/traffic/pools/" + response.json()["id"]
        for _ in range(6):
            deployments = api.get(url + "/deployments").json()
            if deployments[0]["status"] == "succeeded":
                break
        assert deployments[0]["status"] == "succeeded"
        assert deployments[0]["appliedRevision"] == 1
        assert api.post(url + "/certificates").status_code == 202
        for _ in range(6):
            api.get(url + "/certificates")
        assert api.get(url + "/certificates").json()["status"] == "succeeded"
        api.cookies.clear()
        api.headers.pop("X-CSRF-Token")
        login = api.post(
            "/api/v1/auth/login", json={"login": "viewer", "password": PASSWORD}
        )
        api.headers["X-CSRF-Token"] = login.json()["session"]["csrfToken"]
        assert api.get("/api/v1/traffic/pools").status_code == 403
        assert api.post(url + "/reconcile").status_code == 403
