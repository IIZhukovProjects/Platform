"""Real lazy-router HTTP dispatch must keep authorization and audit templates."""
from types import SimpleNamespace

from fastapi import APIRouter,FastAPI,Request
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
import pytest
from starlette.routing import Match
from platform_backend.api.common.route_matching import match_route
from platform_backend.api.tests.support import api,store
from platform_backend.api.tests.test_identity import enroll, invite, login, setup, PASSWORD
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps.repository import set_host_projects


def test_nested_lazy_router_prefix_parameters_methods_and_custom_matching():
    seen=[]
    class ScopedRoute(APIRoute):
        def matches(self,scope):
            if (b'x-deny-route',b'yes') in scope.get('headers',[]):return Match.NONE,{}
            return super().matches(scope)
    app=FastAPI();parent=APIRouter();child=APIRouter(route_class=ScopedRoute)
    @child.get('/devices/{id:int}')
    def device(id:int):return {'id':id}
    parent.include_router(child,prefix='/users/{owner}')
    app.include_router(parent,prefix='/api/v1')
    @app.get('/api/v1/plain/{name}')
    def plain(name:str):return {'name':name}
    @app.middleware('http')
    async def capture(request:Request,next):
        seen.append(match_route(app.routes,request.scope));return await next(request)
    with TestClient(app) as client:
        assert client.get('/api/v1/users/alice/devices/17').json()=={'id':17}
        assert seen[-1]==('/api/v1/users/{owner}/devices/{id:int}',{'owner':'alice','id':17})
        assert client.post('/api/v1/users/alice/devices/17').status_code==405
        assert seen[-1] is None
        assert client.get('/api/v1/users/alice/devices/17',headers={'x-deny-route':'yes'}).status_code==404
        assert seen[-1] is None
        assert client.get('/api/v1/plain/name').status_code==200
        assert seen[-1]==('/api/v1/plain/{name}',{'name':'name'})


def test_unsupported_full_match_is_refused_instead_of_becoming_unmatched():
    class Unknown:
        def matches(self,scope):return Match.FULL,{}
    with pytest.raises(RuntimeError,match='authorization'):match_route([Unknown()],{'type':'http'})


def test_actual_platform_internet_configuration_control_token_and_anonymous(api):
    response=api.get('/api/v1/network/internet/configuration')
    assert response.status_code==200,response.text
    with TestClient(api.app) as anonymous:
        assert anonymous.get('/api/v1/network/internet/configuration').status_code==401


def test_actual_session_admin_and_nonadmin_are_authorized_before_included_handler(setup):
    app,admin,repo,settings=setup
    assert admin.get('/api/v1/network/internet/configuration').status_code==200
    import time
    from platform_backend.modules.identity.passwords import password_hash
    with repo.transaction() as records:
        records.add('users',id='viewer-route',email='viewer-route@example.org',login='viewer-route',
            name='Viewer',password_hash=password_hash(PASSWORD),status='active',is_admin=False,
            email_verified=True,created_at=time.time(),revision=1)
    with TestClient(app) as viewer:
        login=viewer.post('/api/v1/auth/login',json={'login':'viewer-route','password':PASSWORD})
        assert login.status_code==200
        assert viewer.get('/api/v1/network/internet/configuration').status_code==403


def project_invitation(admin, project, permissions):
    role = admin.post("/api/v1/roles", json={
        "key": "scoped-reader", "name": "Scoped reader",
        "permissions": permissions, "scopeTypes": ["project"],
    })
    assert role.status_code == 201
    return invite(admin, memberships=[{
        "roleId": role.json()["id"],
        "scope": {"type": "project", "projectId": project},
    }])


def test_vps_observability_requires_metrics_permission_on_the_selected_host(setup, store, monkeypatch):
    app, admin, _, _ = setup
    actor = Principal("admin", True)
    project = app.state.projects.create_project(actor, "Assigned")
    other = app.state.projects.create_project(actor, "Unassigned")
    token = project_invitation(admin, project.id, ["vps.read", "vps.metrics.read"])
    set_host_projects(store, "vps_one", [project.id])
    # Neither route can make an upstream request without an active collector.
    monkeypatch.setattr(app.state, "grafana", SimpleNamespace(), raising=False)
    with TestClient(app) as reader:
        paths = ["/api/v1/vps/vps_one/observability/" + name for name in ("grafana-link", "active-alerts")]
        for path in paths:
            assert reader.get(path).status_code == 401
        assert enroll(reader, token).status_code == 201
        login(reader)
        for path in paths:
            for client in (admin, reader):
                result = client.get(path)
                assert result.status_code == 404
                assert result.json()["error"]["message"] == "VPS has no active collector"

        # Both routes must deny an actor whose grant belongs to an unrelated project.
        set_host_projects(store, "vps_one", [other.id])
        for path in paths:
            denied = reader.get(path)
            assert denied.status_code == 403
            assert denied.json()["error"]["message"] == "Permission denied: vps.read"

        # An authorized inventory reader still needs permission to read metrics.
        set_host_projects(store, "vps_one", [project.id])
        token = invite(admin, memberships=[{
            "roleId": "role_vps_read", "scope": {"type": "project", "projectId": project.id},
        }])
        with TestClient(app) as inventory:
            assert enroll(inventory, token, "inventory", "inventory@example.org").status_code == 201
            login(inventory, "inventory")
            for path in paths:
                denied = inventory.get(path)
                assert denied.status_code == 403
                assert denied.json()["error"]["message"] == "Permission denied: vps.metrics.read"


def test_catalog_scoped_observability_and_personal_telegram_use_real_router_security(setup, monkeypatch):
    app, admin, _, _ = setup
    catalog = app.state.projects
    actor = Principal("admin", True)
    project = catalog.create_project(actor, "Assigned")
    other = catalog.create_project(actor, "Unassigned")
    application = catalog.add_application(actor, project.id, "Application", "github",
                                          "https://github.com/example/example", None, ["prod"])
    environment, = catalog.environments(actor, application.id)
    service = catalog.create_service(actor, application.id, {"key": "example", "name": "Example"})
    target = app.state.dynamic_config.register(actor, service.id, environment.id, {
        "type": "object", "additionalProperties": False, "properties": {},
    })
    zones = app.state.observability_workloads.zones
    monkeypatch.setattr(app.state, "grafana", SimpleNamespace(zones=zones), raising=False)
    token = project_invitation(admin, project.id, ["project.read", "config.read", "observability.read"])
    service_path = f"/api/v1/services/{service.id}"
    config_path = f"/api/v1/configurations/{target.id}"
    telegram_path = "/api/v1/me/alert-telegram"
    with TestClient(app) as reader:
        assert reader.get(service_path).status_code == 401
        assert reader.delete(config_path, headers={"If-Match": "0"}).status_code == 401
        assert reader.put(telegram_path, json={"enabled": False}).status_code == 401
        assert enroll(reader, token).status_code == 201
        login(reader)
        assert reader.get(service_path).status_code == 200
        assert reader.delete(config_path, headers={"If-Match": "0"}).status_code == 403
        assert reader.put(telegram_path, json={"enabled": False}, headers={"X-CSRF-Token": "invalid"}).status_code == 403
        telegram = reader.put(telegram_path, json={"enabled": False})
        assert telegram.status_code == 409
        assert telegram.json()["error"]["message"] == "Personal settings require the Platform bot"
        for resource in ("active-alerts", "grafana-links", "grafana-links/metrics"):
            result = reader.get(f"/api/v1/projects/{project.id}/observability/{resource}")
            assert result.status_code == 404
            assert result.json()["error"]["message"] == "Project has no observability zone"
            denied = reader.get(f"/api/v1/projects/{other.id}/observability/{resource}")
            assert denied.status_code == 403
            assert denied.json()["error"]["message"] == "Permission denied: observability.read"
    assert admin.delete(config_path, headers={"If-Match": "0", "X-CSRF-Token": "invalid"}).status_code == 403
    assert admin.delete(config_path, headers={"If-Match": "0"}).status_code == 204


def test_server_timing_measures_synced_audit_and_preserves_auth_headers(setup, store, monkeypatch):
    import math
    import re
    import time
    from sqlalchemy import select
    from platform_backend.modules.network.repository import audit
    app, admin, _, _ = setup
    journal = app.state.network_access.repository
    original_start, original_finish = journal.journal, journal.finish
    def start(**values):
        time.sleep(.02)
        return original_start(**values)
    def finish(*values):
        time.sleep(.03)
        return original_finish(*values)
    monkeypatch.setattr(journal, 'journal', start)
    monkeypatch.setattr(journal, 'finish', finish)
    response = admin.get('/api/v1/projects')
    assert response.status_code == 200
    header = response.headers['Server-Timing']
    metrics = {}
    for value in header.split(', '):
        assert re.fullmatch(r'[a-z_]+;dur=[0-9]+\.[0-9]{2}', value), header
        name, duration = value.split(';dur=')
        metrics[name] = float(duration)
    assert set(metrics) == {'auth', 'audit_start', 'handler_headers', 'audit_finish'}
    assert all(math.isfinite(v) and v >= 0 for v in metrics.values())
    assert metrics['audit_start'] >= 20 and metrics['audit_finish'] >= 30
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.headers['X-Content-Type-Options'] == 'nosniff'
    assert response.headers['X-Request-Id'].startswith('request_')
    with store.engine.connect() as connection:
        row = connection.execute(select(audit).where(audit.c.id == response.headers['X-Request-Id'])).mappings().one()
        assert row['status'] == 200 and row['finished_at'] is not None
    # Instrumentation must neither bypass CSRF nor replace the JSON denial.
    denied = admin.post('/api/v1/projects', json={'name':'must-not-be-created'}, headers={'X-CSRF-Token':'wrong'})
    assert denied.status_code == 403 and denied.json()['error']['code'] == 'FORBIDDEN'
    assert 'audit_finish;dur=' in denied.headers['Server-Timing']
    assert denied.headers['Cache-Control'] == 'no-store'
    assert admin.get('/api/v1/projects').json() == []
