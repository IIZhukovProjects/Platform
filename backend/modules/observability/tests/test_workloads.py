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
        # The mock catalog also includes published, unused schema targets.
        # Remove them explicitly. A catalog deletion cannot cascade into history.
        for config in admin.get("/api/v1/configurations").json():
            if config["applicationName"] == current["name"] and config["projectId"] == current["projectId"]:
                assert config["canDelete"]
                removed = admin.delete("/api/v1/configurations/" + config["id"],
                                       headers={"If-Match": str(config["revision"])})
                assert removed.status_code == 204, removed.text
        headers = {"If-Match": str(current["revision"])}
        blocked = admin.delete(prefix, headers=headers)
        assert blocked.status_code == 409 and "workload" in blocked.json()["error"]["message"]
        assert admin.get(prefix).status_code == 200
        identity = created["identity"]["id"]
        assert admin.delete(prefix + "/observability-identities/" + identity).status_code == 204
        deleted = admin.delete(prefix, headers=headers)
        assert deleted.status_code == 204, deleted.text
        assert admin.get(prefix).status_code == 404
        assert workload.post("/api/v1/observability/workload-token", json={}).status_code == 401


def test_workload_secret_requires_runtime_binding_and_reads_latest_version():
    app = create_app(delay=0)
    with TestClient(app) as admin, TestClient(app) as workload:
        login(admin, "admin")
        _, prefix, path = provision(admin, app)
        provisioned = admin.post(path)
        assert provisioned.status_code == 201, provisioned.text
        identity = provisioned.json()["identity"]
        environment = provisioned.json()["runtime"]["environment"]
        credential = environment["PLATFORM_OBSERVABILITY_CREDENTIAL"]
        workload.headers["Authorization"] = "Bearer " + credential
        binding = {
            "projectId": "lectify",
            "applicationId": identity["applicationId"],
            "environmentId": identity["environmentId"],
            "serviceId": identity["serviceId"],
        }
        secret = admin.post(
            "/api/v1/secrets",
            json={"name": "Provider key", "bindings": [binding], "value": "first-fixture-key"},
        )
        assert secret.status_code == 201, secret.text
        ident = secret.json()["id"]
        path = f"/api/v1/runtime/secrets/{ident}"
        management_path = f"/api/v1/secrets/{ident}"
        assert workload.get(path).status_code == 404
        assert admin.get(path).status_code == 401
        assert workload.get(management_path).status_code == 401

        revision = secret.json()["revision"]
        broad = admin.patch(
            management_path,
            headers={"If-Match": str(revision)},
            json={"bindings": [{**binding, "serviceId": None, "runtime": True}]},
        )
        assert broad.status_code == 422
        updated = admin.patch(
            management_path,
            headers={"If-Match": str(revision)},
            json={"bindings": [{**binding, "runtime": True}]},
        )
        assert updated.status_code == 200, updated.text
        head = workload.head(path)
        assert head.status_code == 204 and not head.content
        assert head.headers["Cache-Control"] == "no-store"
        result = workload.get(path)
        assert result.status_code == 200, result.text
        assert result.headers["Cache-Control"] == "no-store"
        assert result.json() == {"value": "first-fixture-key", "version": 1}

        rotated = admin.patch(
            management_path,
            headers={"If-Match": str(updated.json()["revision"])},
            json={"value": "rotated-fixture-key"},
        )
        assert rotated.status_code == 200, rotated.text
        assert workload.get(path).json() == {"value": "rotated-fixture-key", "version": 2}
        audit = admin.get(management_path + "/audit-events").json()
        reads = [row for row in audit if row["action"] == "reveal-runtime"]
        assert sorted(row["version"] for row in reads) == [1, 2]
        assert {row["actorId"] for row in reads} == {"workload:" + identity["id"]}

        disabled = admin.patch(
            management_path,
            headers={"If-Match": str(rotated.json()["revision"])},
            json={"bindings": [binding]},
        )
        assert disabled.status_code == 200, disabled.text
        assert workload.get(path).status_code == 404
        assert admin.delete(prefix + "/observability-identities/" + identity["id"]).status_code == 204
        assert workload.get(path).status_code == 401
