# ruff: noqa: F401, F811
import json

import pytest
from fastapi.testclient import TestClient
from platform_backend.app import create_app
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.service import Principal
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.projects.service import ProjectService
from platform_backend.modules.traffic.models import PoolSpec
from platform_backend.modules.traffic.repository import TrafficRepository
from platform_backend.modules.traffic.service import TrafficService
from platform_backend.modules.vps.tests.support import TOKEN, store
from pydantic import ValidationError

ADMIN = Principal("service:control", True)


@pytest.fixture
def setup(store):
    projects = ProjectService(
        ProjectRepository(store.engine), {"github": lambda url: url}
    )
    project = projects.create_project(ADMIN, "Edge")
    app = projects.add_application(
        ADMIN,
        project.id,
        "API",
        "github",
        "https://github.com/example/app.git",
        None,
        ["prod"],
    )
    service = projects.create_service(
        ADMIN, app.id, {"key": "gateway", "name": "Gateway"}
    )
    env = projects.repository.all("environments", application_id=app.id)[0]
    spec = PoolSpec.model_validate(
        {
            "name": "public",
            "acmeEmail": "admin@example.com",
            "nodes": [{"vpsId": "vps_one", "bindAddress": "192.0.2.1"}],
            "backends": [
                {
                    "id": "api",
                    "projectId": project.id,
                    "applicationId": app.id,
                    "environmentId": env.id,
                    "serviceId": service.id,
                    "replicas": [{"id": "r1", "vpsId": "vps_one", "port": 8081}],
                }
            ],
            "routes": [
                {"id": "api", "hostname": "api.example.com", "backendPoolId": "api"}
            ],
        }
    )
    return TrafficService(TrafficRepository(store), projects.repository), spec


def test_atomic_create_revision_and_node_jobs(setup, store):
    service, spec = setup
    pool = service.create(ADMIN, spec)
    deployment = service.deployments(ADMIN, pool.id)[0]
    assert deployment.status == "queued" and deployment.appliedRevision is None
    job = store.get_job(deployment.operationId)
    assert job["kind"] == "traffic.apply" and json.loads(job["input"])["revision"] == 1
    assert service.update(ADMIN, pool.id, spec, 1).revision == 2
    with pytest.raises(DomainError, match="changed"):
        service.update(ADMIN, pool.id, spec, 1)
    assert service.get(ADMIN, pool.id).revision == 2


def test_permissions_and_no_domain_or_vps_conflict(setup):
    service, spec = setup
    with pytest.raises(DomainError, match="traffic.manage"):
        service.create(Principal("viewer", False), spec)
    service.create(ADMIN, spec)
    with pytest.raises(DomainError, match="Domain"):
        service.create(ADMIN, spec)
    different = spec.model_copy(deep=True)
    different.routes[0].hostname = "other.example.com"
    with pytest.raises(DomainError, match="VPS"):
        service.create(ADMIN, different)
    assert len(service.list(ADMIN)) == 1


def test_ownership_reserved_ports_and_private_ingress(setup):
    service, spec = setup
    original = spec.model_dump()
    spec.nodes[0].bindAddress = "10.77.0.1"
    with pytest.raises(DomainError, match="private ingress"):
        service.create(ADMIN, spec)
    spec = PoolSpec.model_validate(original)
    spec.backends[0].replicas[0].port = 1111
    with pytest.raises(DomainError, match="Reserved"):
        service.create(ADMIN, spec)
    spec = PoolSpec.model_validate(original)
    spec.backends[0].projectId = "missing"
    with pytest.raises(DomainError, match="Catalog"):
        service.create(ADMIN, spec)


@pytest.mark.parametrize(
    "field,value",
    [
        ("hostname", "evil.com;return 200"),
        ("hostname", "*.example.com"),
        ("hostname", "127.0.0.1"),
        ("pathPrefix", "/;return"),
        ("pathPrefix", "/.well-known/acme-challenge/hijack"),
        ("pathPrefix", "/../admin"),
    ],
)
def test_injection_and_reserved_routes_rejected(setup, field, value):
    _, spec = setup
    data = spec.model_dump()
    data["routes"][0][field] = value
    with pytest.raises(ValidationError):
        PoolSpec.model_validate(data)


@pytest.mark.parametrize("format", ["json", "yaml"])
def test_config_import_and_http_policy(setup, store, format):
    _, spec = setup
    with TestClient(
        create_app(store, TOKEN), headers={"Authorization": "Bearer " + TOKEN}
    ) as api:
        host_options=api.get("/api/v1/traffic/hosts")
        assert host_options.status_code==200
        assert set(host_options.json()[0])=={"id","name","meshAddress"}
        created = api.post("/api/v1/traffic/pools", json=spec.model_dump())
        assert created.status_code == 201, created.text
        pool = created.json()
        assert api.get("/api/v1/traffic/pools").json()[0]["id"] == pool["id"]
        url = "/api/v1/traffic/pools/" + pool["id"]
        response = api.post(
            url + "/import",
            json={
                "revision": 1,
                "content": spec.model_dump_json()
                if format == "json"
                else __import__("yaml").safe_dump(spec.model_dump()),
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["revision"] == 2
        assert (
            api.post(
                url + "/import",
                json={"revision": 2, "content": "!!python/object:bad {}"},
            ).status_code
            == 422
        )
        assert api.get(url + "/config").json() == spec.model_dump()
        assert api.get(url + "/deployments").json()[0]["desiredRevision"] == 2
        assert api.post(url + "/reconcile").status_code == 202


def test_catalog_reference_is_retained_until_all_nodes_apply(setup):
    service, spec = setup
    pool = service.create(ADMIN, spec)
    with (
        service.projects.transaction() as catalog,
        pytest.raises(DomainError, match="public proxy"),
    ):
        catalog.remove("services", spec.backends[0].serviceId)
    updated = spec.model_copy(deep=True)
    updated.routes = []
    updated.backends = []
    service.update(ADMIN, pool.id, updated, 1)
    with (
        service.projects.transaction() as catalog,
        pytest.raises(DomainError, match="public proxy"),
    ):
        catalog.remove("services", spec.backends[0].serviceId)
    deployment = service.deployments(ADMIN, pool.id)[0]
    service.repository.acknowledge("vps_one", deployment.operationId, 2)
    with service.projects.transaction() as catalog:
        catalog.remove("services", spec.backends[0].serviceId)


def test_applied_revision_survives_retry_and_delete_releases_vps(setup):
    service, spec = setup
    pool = service.create(ADMIN, spec)
    deployment = service.deployments(ADMIN, pool.id)[0]
    service.repository.acknowledge("vps_one", deployment.operationId, 1)
    old = service.repository.assignment("vps_one")
    service.reconcile(ADMIN, pool.id)
    new = service.repository.assignment("vps_one")
    assert new["generation"] > old["generation"]
    assert service.deployments(ADMIN, pool.id)[0].appliedRevision == 1
    stops = service.delete(ADMIN, pool.id, 1)
    assert len(stops) == 1 and not stops[0].enabled
    service.repository.acknowledge("vps_one", stops[0].operationId, 2)
    service.repository.release("vps_one", stops[0].operationId)
    assert service.repository.assignment("vps_one") is None
    with pytest.raises(DomainError, match="not found"):
        service.get(ADMIN, pool.id)


def test_domain_cannot_move_until_old_nginx_configuration_is_applied(setup, store):
    from platform_backend.modules.vps.repository import hosts
    from sqlalchemy import insert

    service, spec = setup
    pool = service.create(ADMIN, spec)
    empty = spec.model_copy(deep=True)
    empty.routes = []
    empty.backends = []
    service.update(ADMIN, pool.id, empty, 1)
    row = store.host("vps_one")
    row.update(id="vps_two", name="two", mesh_ip="10.77.0.2")
    with store.engine.begin() as c:
        c.execute(insert(hosts).values(**row))
    other = spec.model_copy(deep=True)
    other.nodes[0].vpsId = "vps_two"
    other.nodes[0].bindAddress = "192.0.2.2"
    with pytest.raises(DomainError, match="Domain"):
        service.create(ADMIN, other)
    deployment = service.deployments(ADMIN, pool.id)[0]
    service.repository.acknowledge("vps_one", deployment.operationId, 2)
    assert service.create(ADMIN, other).id != pool.id
