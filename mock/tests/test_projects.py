"""Frontend catalog workflows over production routes with synthetic repository IO."""

import pytest
from fastapi.testclient import TestClient
from mock.app import create_app
from mock.runtime import PASSWORD


def login(client, name="admin"):
    response = client.post(
        "/api/v1/auth/login", json={"login": name, "password": PASSWORD}
    )
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = response.json()["session"]["csrfToken"]


def test_catalog_workflow_and_scoped_access(monkeypatch):
    import socket

    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *a, **k: pytest.fail("Network access in mock"),
    )
    app = create_app(delay=0)
    with TestClient(app) as client:
        login(client)
        assert client.get("/api/v1/projects").json()[0]["id"] == "lectify"
        project = client.post("/api/v1/projects", json={"name": "New project"}).json()
        aid = client.post(
            "/api/v1/projects/" + project["id"] + "/applications",
            json={
                "name": "Backend",
                "repository": {"url": "https://github.com/example/backend"},
                "environments": ["prod"],
            },
        ).json()["id"]
        application = client.get("/api/v1/applications/" + aid).json()
        rid = application["repositoryId"]
        assert len(client.get("/api/v1/applications/" + aid + "/services").json()) == 2
        reads = app.state.mock_runtime.project_provider.snapshot_reads
        response = client.post("/api/v1/repositories/" + rid + "/sync", json={})
        assert response.status_code == 202
        result = client.get("/api/v1/repository-syncs/" + response.json()["id"]).json()
        assert result["status"] == "succeeded" and result["changed"] is False
        assert app.state.mock_runtime.project_provider.snapshot_reads == reads
        login(client, "viewer")
        assert [p["id"] for p in client.get("/api/v1/projects").json()] == ["lectify"]
        assert client.get("/api/v1/projects/" + project["id"]).status_code == 403
        assert (
            client.post("/api/v1/projects", json={"name": "Forbidden"}).status_code
            == 403
        )
        assert (
            client.post("/api/v1/repositories/" + rid + "/sync", json={}).status_code
            == 403
        )


def test_seeded_catalog_states_and_recovery():
    with TestClient(create_app(delay=0)) as client:
        login(client)
        projects = client.get("/api/v1/projects").json()
        assert {project["id"] for project in projects} == {"lectify", "prj_empty"}
        assert client.get("/api/v1/projects/prj_empty/applications").json() == []
        applications = client.get("/api/v1/projects/lectify/applications").json()
        assert len(applications) == 3
        frontend = next(app for app in applications if app["name"] == "Frontend")
        assert [env["kind"] for env in client.get("/api/v1/applications/" + frontend["id"] + "/environments").json()] == ["prod"]
        services = client.get("/api/v1/projects/lectify/services").json()
        assert any(service["source"] == "manual" for service in services)
        assert any(service["discoveryStatus"] == "missing" for service in services)
        broken = next(app for app in applications if app["name"] == "Broken manifests")
        path = "/api/v1/repositories/" + broken["repositoryId"]
        repository = client.get(path).json()
        assert repository["syncStatus"] == "failed" and repository["syncError"]
        response = client.patch(path, json={"ref": "fixed"}, headers={"If-Match": str(repository["revision"])})
        assert response.status_code == 200
        recovered = client.get(path).json()
        assert recovered["syncStatus"] == "succeeded" and recovered["syncError"] is None
        assert client.get("/api/v1/applications/" + broken["id"] + "/services").json()[0]["key"] == "repaired"
