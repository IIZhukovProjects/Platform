from fastapi.testclient import TestClient

from mock.app import create_app
from mock.tests.test_projects import login


def test_secret_http_workflow_and_redaction():
    with TestClient(create_app(delay=0)) as client:
        login(client)
        rows = client.get("/api/v1/secrets").json()
        assert {"Example API token", "Demo PostgreSQL credential"} <= {
            s["name"] for s in rows
        }
        shared = next(s for s in rows if s["name"] == "Example API token")
        assert len(shared["bindings"]) == 2
        created = client.post(
            "/api/v1/secrets",
            json={
                "name": "TOKEN",
                "value": "very-sensitive-token",
                "bindings": [{"projectId": "lectify"}],
            },
        )
        assert created.status_code == 201
        secret = created.json()
        assert "very-sensitive-token" not in created.text
        path = "/api/v1/secrets/" + secret["id"]
        assert client.patch(path, json={"value": "next"}).status_code == 422
        updated = client.patch(path, json={"value": "next"}, headers={"If-Match": "1"})
        assert updated.status_code == 200 and updated.json()["currentVersion"] == 2
        revealed = client.post(path + "/reveal", json={"version": 1})
        assert revealed.json()["value"] == "very-sensitive-token"
        assert revealed.headers["cache-control"] == "no-store"
        assert len(client.get(path + "/versions").json()) == 2
        assert "very-sensitive-token" not in client.get(path + "/audit-events").text
        invalid = client.post(
            "/api/v1/secrets", json={"name": "", "value": "do-not-echo", "bindings": []}
        )
        assert invalid.status_code == 422 and "do-not-echo" not in invalid.text
        invalid = client.patch(path, json={"value": None}, headers={"If-Match": "2"})
        assert invalid.status_code == 422
        login(client, "viewer")
        visible = client.get("/api/v1/secrets").json()
        assert len(visible) == 2
        assert all(b["projectId"] == "lectify" for s in visible for b in s["bindings"])
        assert client.post(path + "/reveal", json={}).status_code == 403
        assert client.delete(path, headers={"If-Match": "2"}).status_code == 403
        login(client)
        assert client.delete(path, headers={"If-Match": "2"}).status_code == 204
        assert client.post(path + "/reveal", json={}).status_code == 409
