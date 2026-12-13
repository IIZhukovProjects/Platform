import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from platform_backend.api.common.errors import install_domain_errors
from platform_backend.api.deployments.routers import create_router as delivery_router
from platform_backend.api.dynamic_config.routers import create_router as config_router
from platform_backend.api.projects.routers import create_router as project_router
from platform_backend.common.errors import DomainError
from platform_backend.modules.delivery.management import Delivery
from platform_backend.modules.delivery.repository import DeliveryRepository, jobs, releases
from platform_backend.modules.dynamic_config.repository import ConfigRepository, deletion_archive, publications, targets
from platform_backend.modules.dynamic_config.service import ConfigService
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.observability.workloads import RuntimeEnvironment, WorkloadService
from platform_backend.modules.projects.management import ProjectService
from platform_backend.modules.projects.models import Service
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.vps.tests.support import store


ADMIN = Principal("admin", True)
SCHEMA = {"type": "object", "additionalProperties": False, "properties": {"enabled": {"type": "boolean"}}}
OTHER_SCHEMA = {"type": "object", "additionalProperties": False, "properties": {"rate": {"type": "integer"}}}


@pytest.fixture
def setup(store):
    catalog = ProjectRepository(store.engine)
    projects = ProjectService(catalog, {"github": lambda url: url})
    config = ConfigService(ConfigRepository(store.engine), catalog)
    project = projects.create_project(ADMIN, "Example")
    application = projects.add_application(ADMIN, project.id, "Application", "github",
                                           "https://example.invalid/repo", None, ["prod"])
    environment, = projects.environments(ADMIN, application.id)
    service = projects.create_service(ADMIN, application.id, {"key": "llm", "name": "LLM"})
    service = Service.model_validate({**service.model_dump(), "source": "manifest",
                                      "manifestPath": "services/llm/service.yaml", "sourcePath": "services/llm",
                                      "definition": {"service": {"name": "LLM"}}})
    with catalog.transaction() as records:
        records.save("services", service)

    app = FastAPI()
    app.add_exception_handler(HTTPException, http_exception_handler)
    install_domain_errors(app)
    app.include_router(config_router(config))
    app.include_router(project_router(projects))
    app.include_router(delivery_router(Delivery(DeliveryRepository(store.engine), catalog, None, None)))
    reader = Principal("reader", False, grants=(("project", project.id, ("project.read", "config.read")),))
    outsider = Principal("outsider", False, grants=(("project", "other", ("project.update", "config.schema.manage")),))

    @app.middleware("http")
    async def principal(request: Request, call_next):
        request.state.principal = {"reader": reader, "outsider": outsider}.get(request.headers.get("X-Test-Role"), ADMIN)
        return await call_next(request)

    with TestClient(app) as client:
        yield SimpleNamespace(store=store, catalog=catalog, projects=projects, config=config, project=project,
                              application=application, environment=environment, service=service, client=client)


def make_missing(setup):
    missing = setup.service.model_copy(update={"discoveryStatus": "missing", "revision": 2})
    with setup.catalog.transaction() as records:
        records.save("services", missing)
    return missing


def register(setup, schema=SCHEMA):
    return setup.config.register(ADMIN, setup.service.id, setup.environment.id, schema)


def config_path(target):
    return "/api/v1/configurations/" + target.id


def service_path(setup):
    return "/api/v1/services/" + setup.service.id


def test_config_status_and_rbac_recheck_before_delete(setup):
    target = register(setup)
    path = config_path(target)
    listed, = setup.client.get("/api/v1/configurations").json()
    assert (listed["status"], listed["canDelete"], listed["revision"]) == ("unused", True, 0)
    read = setup.client.get(path, headers={"X-Test-Role": "reader"}).json()
    assert (read["status"], read["canDelete"], read["revision"]) == ("unused", False, 0)
    assert setup.client.delete(path, headers={"If-Match": "0", "X-Test-Role": "reader"}).status_code == 403
    assert setup.client.delete(path, headers={"If-Match": "0", "X-Test-Role": "outsider"}).status_code == 403
    assert setup.client.delete(path).status_code == 422

    # A credential issued after the list read is checked under the delete lock.
    credential, _ = setup.config.issue(ADMIN, target.id)
    assert setup.client.delete(path, headers={"If-Match": "0"}).status_code == 409
    detail = setup.client.get(path).json()
    assert (detail["status"], detail["canDelete"], detail["revision"]) == ("active", False, 0)
    setup.config.revoke(ADMIN, target.id, credential.id)
    setup.config.publish(ADMIN, target.id, 0, values={"enabled": True})
    assert setup.client.delete(path, headers={"If-Match": "0"}).status_code == 412
    assert setup.client.get(path + "/revisions").json()[0]["revision"] == 1
    with setup.store.engine.connect() as connection:
        target_payload = connection.scalar(select(targets.c.payload).where(targets.c.id == target.id))
        publication = connection.scalar(select(publications.c.payload).where(publications.c.target_id == target.id))
        assert connection.scalar(select(deletion_archive.c.target_id)) is None
    assert setup.client.delete(path, headers={"If-Match": '"1"'}).status_code == 204
    assert setup.client.get(path).status_code == 404
    with setup.store.engine.connect() as connection:
        archived = connection.execute(select(deletion_archive).where(deletion_archive.c.target_id == target.id)
                                      .order_by(deletion_archive.c.revision)).all()
        assert [(row.revision, row.payload, row.deleted_by) for row in archived] == [
            (0, target_payload, ADMIN.user_id), (1, publication, ADMIN.user_id),
        ]
        assert all(row.deleted_at for row in archived)


def test_active_schema_and_pending_delivery_protect_the_right_targets(setup):
    live, retired = register(setup), register(setup, OTHER_SCHEMA)
    environment = setup.environment.id
    delivery = DeliveryRepository(setup.store.engine)
    with delivery.transaction(write=True) as records:
        records.add(releases, "release_current", {"manifest": {"components": {"llm": {"schema_": SCHEMA}}}},
                    application=setup.application.id)
        records.save_environment({**records.environment(environment), "active": {
            "releaseId": "release_current", "instances": [{"serviceId": setup.service.id, "component": "llm"}],
        }})
    assert setup.client.get(config_path(live)).json()["status"] == "active"
    assert setup.client.get(config_path(retired)).json()["status"] == "unused"
    assert setup.client.delete(config_path(live), headers={"If-Match": "0"}).status_code == 409

    with delivery.transaction(write=True) as records:
        records.save_environment({**records.environment(environment), "operationId": "deploy_pending"})
    assert setup.client.delete(config_path(retired), headers={"If-Match": "0"}).status_code == 409
    with delivery.transaction(write=True) as records:
        records.save_environment({**records.environment(environment), "operationId": None})
    assert setup.client.delete(config_path(retired), headers={"If-Match": "0"}).status_code == 204


def test_active_deployment_receipt_protects_config_even_after_credential_revocation(setup):
    target = register(setup)
    environment = setup.environment.id
    with DeliveryRepository(setup.store.engine).transaction(write=True) as records:
        records.add(releases, "release_current", {"manifest": {"components": {"llm": {}}}},
                    application=setup.application.id)
        job = records.queue(setup.application.id, ADMIN.user_id, "deploy", {}, "deploy-test", environment)
        job.update(status="succeeded", steps=[{"name": "configuration/llm", "result": {"targetId": target.id}}])
        records.save(jobs, job["id"], job, status="succeeded")
        records.save_environment({**records.environment(environment), "active": {
            "deploymentId": job["id"], "releaseId": "release_current",
            "instances": [{"serviceId": setup.service.id, "component": "llm"}],
        }})
    assert setup.client.get(config_path(target)).json()["status"] == "active"
    assert setup.client.delete(config_path(target), headers={"If-Match": "0"}).status_code == 409


def test_unknown_service_identity_in_live_instance_protects_config(setup):
    target = register(setup)
    environment = setup.environment.id
    with DeliveryRepository(setup.store.engine).transaction(write=True) as records:
        records.save_environment({**records.environment(environment), "active": {
            "releaseId": "release_old", "instances": [{"component": "llm"}],
        }})
    assert setup.client.get(config_path(target)).json()["status"] == "active"
    assert setup.client.delete(config_path(target), headers={"If-Match": "0"}).status_code == 409


def test_missing_service_can_be_read_but_deletion_is_guarded(setup):
    path = service_path(setup)
    target = register(setup)
    assert setup.client.get(path).json()["canDelete"] is False
    assert setup.client.delete(path, headers={"If-Match": "1"}).status_code == 409
    missing = make_missing(setup)
    response = setup.client.get(path)
    assert response.status_code == 200 and response.json()["discoveryStatus"] == "missing"
    assert response.json()["definition"] == missing.definition
    assert response.json()["canDelete"] is False
    overview = setup.client.get("/api/v1/deployments", params={"applicationId": setup.application.id})
    assert overview.status_code == 200
    assert overview.json()["deliveries"][setup.application.id]["environments"][0]["id"] == setup.environment.id
    assert setup.client.patch(path, json={"name": "Changed"}, headers={"If-Match": "2"}).status_code == 409
    assert setup.client.delete(path, headers={"If-Match": "1"}).status_code == 412
    assert setup.client.delete(path, headers={"If-Match": "2", "X-Test-Role": "outsider"}).status_code == 403
    # Service deletion must never silently erase configuration or publications.
    assert setup.client.delete(path, headers={"If-Match": "2"}).status_code == 409
    assert setup.client.get(config_path(target)).status_code == 200
    assert setup.client.delete(config_path(target), headers={"If-Match": "0"}).status_code == 204
    assert setup.client.get(path).json()["canDelete"] is True
    assert setup.client.get(path, headers={"X-Test-Role": "reader"}).json()["canDelete"] is False
    assert setup.client.delete(path, headers={"If-Match": "2"}).status_code == 204
    assert setup.client.get(path).status_code == 404


@pytest.mark.parametrize("reference", ["active", "orphan", "pending", "traffic", "data", "credentials", "secret", "egress"])
def test_missing_service_with_live_reference_returns_409(setup, reference):
    service = make_missing(setup)
    assert setup.client.get(service_path(setup)).json()["canDelete"] is True
    environment = setup.environment.id
    with setup.store.engine.begin() as connection:
        if reference in {"active", "orphan", "pending"}:
            from platform_backend.modules.delivery.repository import Records

            records = Records(connection)
            state = records.environment(environment)
            if reference == "active":
                state["active"] = {"instances": [{"serviceId": service.id}]}
            elif reference == "orphan":
                state.update(id="old_detached_environment", active={"instances": [{"component": "llm"}]})
            else:
                state["operationId"] = "deploy_pending"
            records.save_environment(state)
        elif reference == "traffic":
            from platform_backend.modules.traffic.repository import pools, references

            connection.execute(insert(pools).values(id="pool_test", revision=1, payload="{}"))
            connection.execute(insert(references).values(pool_id="pool_test", kind="services", resource_id=service.id))
        elif reference == "data":
            from platform_backend.modules.data.repository import bindings, clusters

            connection.execute(insert(clusters).values(id="cluster_test", payload="{}"))
            connection.execute(insert(bindings).values(id="binding_test", cluster_id="cluster_test",
                                                      project_id=setup.project.id, service_id=service.id))
        elif reference == "credentials":
            from platform_backend.modules.observability.repository import workload_identities

            connection.execute(insert(workload_identities).values(id="ow_test", project_id=setup.project.id,
                application_id=setup.application.id, environment_id=environment, service_id=service.id,
                secret_hash="synthetic", revoked=0))
        elif reference == "secret":
            from platform_backend.modules.secrets.repository import secrets

            connection.execute(insert(secrets).values(id="sec_test",
                payload=json.dumps({"status": "active", "bindings": [{"serviceId": service.id}]})))
        else:
            from platform_backend.modules.network.egress_repository import Records

            Records(connection).save_config(1, {"bindings": [{"serviceId": service.id}]}, new=True)
    assert setup.client.delete(service_path(setup), headers={"If-Match": "2"}).status_code == 409
    response = setup.client.get(service_path(setup))
    assert response.status_code == 200 and response.json()["canDelete"] is False


def test_missing_service_does_not_read_another_app_deployment_state(setup):
    make_missing(setup)
    other = setup.projects.add_application(ADMIN, setup.project.id, "Other", "github",
                                           "https://example.invalid/other", None, ["prod"])
    other_environment, = setup.projects.environments(ADMIN, other.id)
    with DeliveryRepository(setup.store.engine).transaction(write=True) as records:
        records.save_environment({**records.environment(other_environment.id), "active": {
            "instances": [{"component": "unrelated"}],
        }})
    assert setup.client.get(service_path(setup)).json()["canDelete"] is True
    assert setup.client.delete(service_path(setup), headers={"If-Match": "2"}).status_code == 204


def test_config_list_handles_catalog_names_disappearing_during_a_read(setup, monkeypatch):
    register(setup)
    names = setup.catalog.names
    monkeypatch.setattr(setup.catalog, "names", lambda kind, ids, **kwargs:
                        {} if kind == "services" else names(kind, ids, **kwargs))
    response = setup.client.get("/api/v1/configurations")
    assert response.status_code == 200 and response.json()[0]["serviceName"] == setup.service.id


def test_credential_issuance_rechecks_catalog_after_preparing_scope(setup, monkeypatch):
    workloads = WorkloadService(SimpleNamespace(projects=setup.catalog, repository=SimpleNamespace(engine=setup.store.engine)))

    def prepare(*args):
        make_missing(setup)
        return {"id": "ow_stale", "project_id": setup.project.id, "zone_id": None}, RuntimeEnvironment({})

    monkeypatch.setattr(workloads, "prepare", prepare)
    with pytest.raises(DomainError, match="Workload scope changed"):
        workloads.create(ADMIN, setup.application.id, setup.environment.id, setup.service.id)
    assert workloads.repository.get("ow_stale") is None
