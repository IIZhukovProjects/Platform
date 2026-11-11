from platform_backend.api.tests.support import api, store


def test_catalog_crud_and_revision(api):
    project = api.post("/api/v1/projects", json={"name": "Test"})
    assert project.status_code == 201, project.text
    project = project.json()
    pid = project["id"]
    assert api.get("/api/v1/projects").json()[0]["id"] == pid
    app = api.post(
        f"/api/v1/projects/{pid}/applications",
        json={
            "name": "Backend",
            "repository": {"url": "https://github.com/example/backend.git"},
            "environments": ["prod", "test"],
        },
    )
    assert app.status_code == 201, app.text
    app = app.json()
    aid, rid = app["id"], app["repositoryId"]
    assert api.get(f"/api/v1/repositories/{rid}").json()["syncStatus"] == "queued"
    assert len(api.get(f"/api/v1/applications/{aid}/environments").json()) == 2
    manual = api.post(
        f"/api/v1/applications/{aid}/services", json={"key": "custom", "name": "Custom"}
    )
    assert manual.status_code == 201, manual.text
    manual = manual.json()
    environments = api.get(f"/api/v1/applications/{aid}/environments").json()
    assert all(
        api.get("/api/v1/environments/" + e["id"] + "/services").json()[0]["id"]
        == manual["id"]
        for e in environments
    )
    other = api.post("/api/v1/projects", json={"name": "Other"}).json()
    assert (
        api.get(f"/api/v1/projects/{other['id']}/services/{manual['id']}").status_code
        == 404
    )
    assert (
        api.patch(
            f"/api/v1/projects/{pid}", json={"name": "New"}, headers={"If-Match": "99"}
        ).status_code
        == 412
    )
    assert api.patch(f"/api/v1/projects/{pid}", json={"name": "New"}).status_code == 422
    updated = api.patch(
        f"/api/v1/applications/{aid}",
        json={"environments": ["prod"]},
        headers={"If-Match": "1"},
    )
    assert updated.status_code == 200, updated.text
    assert len(api.get(f"/api/v1/applications/{aid}/environments").json()) == 1
    sync = api.post(f"/api/v1/repositories/{rid}/sync", json={})
    assert sync.status_code == 202
    assert api.get("/api/v1/repository-syncs/" + sync.json()["id"]).status_code == 200
    assert (
        api.delete(f"/api/v1/projects/{pid}", headers={"If-Match": "1"}).status_code
        == 409
    )
    assert (
        api.delete(f"/api/v1/applications/{aid}", headers={"If-Match": "2"}).status_code
        == 204
    )
    assert (
        api.delete(f"/api/v1/projects/{pid}", headers={"If-Match": "1"}).status_code
        == 204
    )


def test_invalid_provider_url_and_duplicate_environments(api):
    pid = api.post("/api/v1/projects", json={"name": "Test"}).json()["id"]
    for url in (
        "https://evil.example/repo",
        "https://user:password@github.com/a/b",
        "http://github.com/a/b",
    ):
        assert (
            api.post(
                f"/api/v1/projects/{pid}/applications",
                json={"name": "Bad", "repository": {"url": url}},
            ).status_code
            == 422
        )
    assert (
        api.post(
            f"/api/v1/projects/{pid}/applications",
            json={
                "name": "Bad",
                "repository": {"url": "https://github.com/a/b"},
                "environments": ["prod", "prod"],
            },
        ).status_code
        == 422
    )
