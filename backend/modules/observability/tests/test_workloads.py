import time
from urllib.parse import unquote

from fastapi.testclient import TestClient
from platform_backend.modules.observability.otlp_gateway import authenticate, tenant_id
from platform_backend.modules.observability.repository import ZoneRepository

from mock.app import create_app

from .test_zones import login


def provision(admin, app):
    zone = admin.post(
        "/api/v1/observability/zones",
        json={
            "name": "Workload zone",
            "primary": {"vpsId": "vps_hub", "failureDomain": "dc-a"},
        },
    ).json()
    response = admin.put(
        "/api/v1/projects/lectify/observability-zone", json={"zoneId": zone["id"]}
    )
    assert response.status_code == 200, response.text
    catalog = app.state.projects.repository
    application = next(
        item
        for item in catalog.all("applications", project_id="lectify")
        if item.name == "Lectify"
    )
    environment = catalog.all("environments", application_id=application.id)[0]
    service = next(
        item
        for item in catalog.all("services", application_id=application.id)
        if item.discoveryStatus == "present"
    )
    prefix = f"/api/v1/applications/{application.id}"
    path = f"{prefix}/environments/{environment.id}/services/{service.id}/observability-identities"
    return zone["id"], prefix, path


def test_workload_refresh_is_scoped_revocable_and_audited():
    app = create_app(delay=0)
    with TestClient(app) as admin, TestClient(app) as workload:
        login(admin, "admin")
        zone, prefix, path = provision(admin, app)
        provisioned = admin.post(path)
        assert provisioned.status_code == 201, provisioned.text
        assert provisioned.headers["Cache-Control"] == "no-store"
        body = provisioned.json()
        ident = body["identity"]["id"]
        credential = body["runtime"]["environment"]["PLATFORM_OBSERVABILITY_CREDENTIAL"]
        persisted = app.state.observability_workloads.repository.get(ident)
        assert credential.split(".", 1)[1] not in str(persisted)
        listing = admin.get(prefix + "/observability-identities")
        assert listing.status_code == 200 and len(listing.json()) == 1
        assert credential not in listing.text and "secret_hash" not in listing.text
        workload.headers["Authorization"] = "Bearer " + credential
        assert workload.get("/api/v1/projects").status_code == 401
        response = workload.post("/api/v1/observability/workload-token", json={})
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        result = response.json()
        assert result["zoneId"] == zone
        assert "PLATFORM_OBSERVABILITY_CREDENTIAL" not in result["environment"]
        key = bytes.fromhex(
            ZoneRepository(app.state.mock_runtime.store).signing_key(zone)
        )
        header = unquote(
            result["environment"]["OTEL_EXPORTER_OTLP_HEADERS"].split("=", 1)[1]
        )
        assert authenticate(key, header) == tenant_id("lectify")
        assert authenticate(key, header, now=time.time() + 301) is None
        assert (
            admin.delete(prefix + "/observability-identities/" + ident).status_code
            == 204
        )
        assert (
            workload.post("/api/v1/observability/workload-token", json={}).status_code
            == 401
        )
        events = admin.get("/api/v1/vpn/audit-events")
        assert events.status_code == 200, events.text
        assert any(row["actorUserId"] == "workload:" + ident for row in events.json())
        assert credential not in events.text
        login(admin, "viewer")
        assert admin.post(path).status_code == 403
        assert admin.get(prefix + "/observability-identities").status_code == 403


def test_removed_application_cannot_refresh_workload_credentials():
    app = create_app(delay=0)
    with TestClient(app) as admin, TestClient(app) as workload:
        login(admin, "admin")
        _, prefix, path = provision(admin, app)
        created = admin.post(path).json()
        workload.headers["Authorization"] = (
            "Bearer "
            + created["runtime"]["environment"]["PLATFORM_OBSERVABILITY_CREDENTIAL"]
        )
        current = admin.get(prefix).json()
        for source in admin.get("/api/v1/documentation/sources").json():
            if source["repositoryId"] == current["repositoryId"]:
                removed = admin.request(
                    "DELETE",
                    "/api/v1/documentation/sources/" + source["id"],
                    json={"revision": source["revision"]},
                )
                assert removed.status_code == 204, removed.text
        deleted = admin.delete(prefix, headers={"If-Match": str(current["revision"])})
        assert deleted.status_code == 204, deleted.text
        assert (
            workload.post("/api/v1/observability/workload-token", json={}).status_code
            == 404
        )
