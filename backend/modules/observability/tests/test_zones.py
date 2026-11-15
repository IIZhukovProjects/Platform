"""Zone access and exclusive assignment through the platform HTTP API."""

from urllib.parse import unquote

import httpx
from fastapi.testclient import TestClient
from platform_backend.modules.observability.otlp_gateway import (
    authenticate,
    read_key,
    tenant_id,
)
from platform_backend.modules.vps.schema import initialize
from sqlalchemy import create_engine, inspect

from mock.app import create_app
from mock.runtime import PASSWORD


def login(client, username):
    result = client.post(
        "/api/v1/auth/login", json={"login": username, "password": PASSWORD}
    )
    assert result.status_code == 200, result.text
    client.headers["X-CSRF-Token"] = result.json()["session"]["csrfToken"]
    return result.json()["user"]["id"]


def test_zone_placement_and_exclusive_assignment():
    app = create_app(
        delay=0,
        observability_client_factory=lambda **_: httpx.Client(
            transport=httpx.MockTransport(lambda request: gateway(request)),
        ),
    )
    zones = "/api/v1/observability/zones"
    assignment = "/api/v1/projects/lectify/observability-zone"
    primary = {"vpsId": "vps_hub", "failureDomain": "dc-a"}
    recovery = {"vpsId": "vps_lectify", "failureDomain": "dc-b"}
    with TestClient(app) as admin, TestClient(app) as viewer:
        login(admin, "admin")
        viewer_id = login(viewer, "viewer")
        assert admin.get(assignment).json() == {"projectId": "lectify", "zoneId": None}
        assert viewer.get(zones).status_code == 403
        assert viewer.get(assignment).status_code == 403
        role = admin.post(
            "/api/v1/roles",
            json={
                "name": "Observability viewer",
                "key": "observability-viewer",
                "permissions": ["observability.read"],
                "scopeTypes": ["project"],
            },
        )
        assert role.status_code == 201, role.text
        membership = admin.post(
            "/api/v1/memberships",
            json={
                "userId": viewer_id,
                "roleId": role.json()["id"],
                "scope": {"type": "project", "projectId": "lectify"},
            },
        )
        assert membership.status_code == 201, membership.text
        assert viewer.get(assignment).status_code == 200
        assert (
            viewer.get("/api/v1/projects/prj_empty/observability-zone").status_code
            == 403
        )
        assert (
            admin.post(
                zones,
                json={
                    "name": "Same site",
                    "primary": primary,
                    "recovery": dict(recovery, failureDomain="dc-a"),
                },
            ).status_code
            == 422
        )
        result = admin.post(
            zones, json={"name": "Production", "primary": primary, "recovery": recovery}
        )
        assert result.status_code == 201, result.text
        zone = result.json()
        assert zone["status"] == "pending"
        assert zone["recovery"] == recovery
        path = zones + "/" + zone["id"] + "/deployments"
        sites = admin.get(path).json()
        assert [item["site"] for item in sites] == ["primary", "recovery"]
        assert len({item["operationId"] for item in sites}) == 2
        assert [item["operationId"] for item in admin.post(path).json()] == [
            item["operationId"] for item in sites
        ]
        assert all("password" not in item for item in sites)
        assert viewer.get(path).status_code == 403
        assert viewer.post(path + "/primary/grafana-credentials").status_code == 403
        assert (
            admin.post(
                zones, json={"name": "production", "primary": primary}
            ).status_code
            == 409
        )
        other = admin.post(zones, json={"name": "Testing", "primary": primary})
        assert other.status_code == 201, other.text
        body = {"zoneId": zone["id"]}
        assert viewer.put(assignment, json=body).status_code == 403
        assert admin.put(assignment, json=body).status_code == 200
        assert admin.put(assignment, json=body).status_code == 200
        assert (
            admin.put(assignment, json={"zoneId": other.json()["id"]}).status_code
            == 409
        )
        assert viewer.get(assignment).json() == {
            "projectId": "lectify", **body, "zoneName": "Production", "grafanaPublicUrl": None,
        }
        repository = app.state.projects.repository
        applications = repository.all("applications", project_id="lectify")
        application = next(item for item in applications if item.name == "Lectify")
        environment = repository.all("environments", application_id=application.id)[0]
        service = next(
            item
            for item in repository.all("services", application_id=application.id)
            if item.discoveryStatus == "present"
        )
        runtime = (
            f"/api/v1/applications/{application.id}/environments/{environment.id}"
            f"/services/{service.id}/observability-runtime"
        )
        assert viewer.post(runtime).status_code == 403
        response = admin.post(runtime)
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        config = response.json()
        assert config["zoneId"] == zone["id"]
        assert len(config["endpoints"]) == 2
        env = config["environment"]
        assert env["OTEL_EXPORTER_OTLP_PROTOCOL"] == "http/protobuf"
        assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == config["fallbackEndpoints"][0]
        assert config["endpoints"][0].startswith("http://primary.obs-")
        assert ".obs.platform.internal:" in config["endpoints"][0]
        assert config["dnsServers"] == ["10.77.0.1"]
        header = unquote(env["OTEL_EXPORTER_OTLP_HEADERS"].split("=", 1)[1])
        from platform_backend.modules.observability.repository import ZoneRepository

        zone_repo = ZoneRepository(app.state.mock_runtime.store)
        # A retry must not revoke live collectors' access to the already applied site.
        records = zone_repo.deployment_records(zone["id"])
        with zone_repo.engine.begin() as connection:
            for row in records:
                zone_repo._enqueue(
                    connection, row["id"], row["host_id"], zone["id"], row["site"], 2
                )
        current = admin.post(runtime)
        assert current.status_code == 200, current.text
        assert current.json()["fallbackEndpoints"] == config["fallbackEndpoints"]
        assert authenticate(
            bytes.fromhex(zone_repo.signing_key(zone["id"])), header
        ) == tenant_id("lectify")
        assert (
            authenticate(
                bytes.fromhex(zone_repo.signing_key(other.json()["id"])), header
            )
            is None
        )
        calls = []
        expected_scope = "lectify"
        key = bytes.fromhex(zone_repo.signing_key(zone["id"]))

        def gateway(request):
            calls.append(request)
            assert request.url.path.startswith("/read/")
            assert "X-Scope-OrgID" not in request.headers
            assert authenticate(key, request.headers["Authorization"]) is None
            assert authenticate(
                read_key(key), request.headers["Authorization"]
            ) == tenant_id(expected_scope)
            if request.url.host == "10.77.0.1":
                return httpx.Response(503)
            return httpx.Response(200, json={"data": ["tenant telemetry"]})

        base = "/api/v1/projects/lectify/observability"
        assert (
            viewer.post(
                "/api/v1/projects/prj_empty/observability/metrics", json={"query": "up"}
            ).status_code
            == 403
        )
        assert (
            viewer.post(
                base + "/metrics/range",
                json={
                    "query": "up",
                    "start": 0,
                    "end": 4000,
                    "step": 1,
                },
            ).status_code
            == 422
        )
        assert not calls
        read = viewer.post(
            base + "/metrics",
            json={"query": "up"},
            headers={
                "X-Scope-OrgID": "another-project",
            },
        )
        assert read.status_code == 200, read.text
        assert read.headers["Cache-Control"] == "no-store"
        assert read.json() == {"data": ["tenant telemetry"]}
        assert len(calls) == 2
        valid_range = viewer.post(
            base + "/metrics/range",
            json={
                "query": "up",
                "start": 0,
                "end": 3600,
                "step": 30,
            },
        )
        assert valid_range.status_code == 200, valid_range.text
        assert calls[-1].url.params["step"] == "30"
        infra = "/api/v1/observability/zones/" + zone["id"] + "/infrastructure"
        before = len(calls)
        assert viewer.post(infra + "/metrics", json={"query": "up"}).status_code == 403
        assert len(calls) == before
        expected_scope = "platform:infrastructure"
        read = admin.post(infra + "/metrics", json={"query": "system_memory_usage"})
        assert read.status_code == 200, read.text
        assert read.headers["Cache-Control"] == "no-store"
        wrong = runtime.replace(service.id, "svc_mock_missing")
        assert admin.post(wrong).status_code == 404


def test_upgrade_from_version_11_preserves_existing_project():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE platform_schema_migrations (version INTEGER PRIMARY KEY, "
            "applied_at FLOAT NOT NULL)"
        )
        connection.exec_driver_sql(
            "INSERT INTO platform_schema_migrations VALUES (?, 0)",
            [(version,) for version in range(1, 12)],
        )
        connection.exec_driver_sql(
            "CREATE TABLE catalog_projects (id VARCHAR PRIMARY KEY, "
            "slug VARCHAR NOT NULL UNIQUE, payload TEXT NOT NULL)"
        )
        connection.exec_driver_sql(
            "INSERT INTO catalog_projects VALUES ('p1', 'p1', '{}')"
        )
    initialize(engine)
    initialize(engine)
    with engine.connect() as connection:
        row = connection.exec_driver_sql(
            "SELECT id, observability_zone_id FROM catalog_projects"
        ).one()
        assert tuple(row) == ("p1", None)
        assert inspect(connection).has_table("observability_deployments")
        assert (
            inspect(connection).get_foreign_keys("catalog_projects")[0][
                "referred_table"
            ]
            == "observability_zones"
        )
