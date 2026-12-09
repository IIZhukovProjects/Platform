import base64
import hashlib
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from platform_backend.app import create_app
from platform_backend.modules.identity.grafana import CLIENT_ID, FLOW
from platform_backend.modules.observability.grafana import DATASOURCES
from platform_backend.modules.observability.otlp_gateway import JSON, PROTOBUF, TEXT, query_media_type, query_target
from platform_backend.modules.observability.project_queries import ProjectQueries

from mock.runtime import Runtime, PASSWORD


def test_grafana_oauth_uses_live_platform_session_and_project_roles(monkeypatch):
    runtime = Runtime(delay=0)
    settings = replace(runtime.settings, grafana_url="https://grafana.example.test",
                       encryption_key="installation-key", public_url="https://platform.example.test")
    app = create_app(store=runtime.store, settings=settings)
    grafana = app.state.grafana
    zone = SimpleNamespace(id="zone")
    monkeypatch.setattr(grafana, "zone", lambda: zone)
    monkeypatch.setattr(grafana, "projects", lambda _: [SimpleNamespace(id="lectify")])
    monkeypatch.setattr(grafana, "sync", lambda actor: grafana.organizations(actor, zone))
    def assigned(actor, project):
        actor.require("observability.read", [project])
        return SimpleNamespace(zoneId=zone.id)
    monkeypatch.setattr(grafana.zones, "assignment", assigned)
    monkeypatch.setattr(ProjectQueries, "query_zone",
                        lambda self, z, tenant, route, params, *, accept=JSON: (
                            b"\x0a\x00" if query_media_type("/read/" + route, accept) == PROTOBUF
                            else {"tenant": tenant, "route": route}
                        ))
    try:
        with TestClient(app, base_url=settings.public_url) as admin, TestClient(
            app, base_url=settings.public_url, follow_redirects=False
        ) as viewer:
            def login(client, user):
                response = client.post("/api/v1/auth/login", json={"login": user, "password": PASSWORD})
                assert response.status_code == 200
                result = response.json()
                client.headers["X-CSRF-Token"] = result["session"]["csrfToken"]
                return result["user"]["id"]

            login(admin, "admin")
            viewer_id = login(viewer, "viewer")
            grant = admin.post("/api/v1/memberships", json={
                "userId": viewer_id, "roleId": "role_observability_read",
                "scope": {"type": "project", "projectId": "lectify"},
            })
            assert grant.status_code == 201
            verifier = "a" * 43
            query = dict(
                client_id=CLIENT_ID, response_type="code", redirect_uri=grafana.oauth.redirect_uri,
                state="s" * 24, code_challenge_method="S256",
                code_challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("="),
            )
            assert viewer.get(FLOW + "/authorize", params={**query, "redirect_uri": "https://evil.test"}).status_code == 422
            authorization = viewer.get(FLOW + "/authorize", params=query)
            assert authorization.status_code == 303
            code = parse_qs(urlsplit(authorization.headers["location"]).query)["code"][0]
            form = dict(grant_type="authorization_code", redirect_uri=query["redirect_uri"], code=code,
                        code_verifier=verifier)
            endpoint, auth = FLOW + "/token", (CLIENT_ID, grafana.oauth.client_secret)
            assert viewer.post(endpoint, data={**form, "code_verifier": "b" * 43}, auth=auth).status_code == 401
            token = viewer.post(endpoint, data=form, auth=auth)
            assert token.status_code == 200
            assert viewer.post(endpoint, data=form, auth=auth).status_code == 401
            bearer = {"Authorization": "Bearer " + token.json()["access_token"]}
            assert viewer.get(FLOW + "/userinfo", headers=bearer).json()["organizations"] == ["lectify"]
            suffix = "/prometheus/api/v1/query?query=up"
            assert viewer.get(DATASOURCES + "/lectify" + suffix, headers=bearer).json()["tenant"] == "lectify"
            endpoint = DATASOURCES + "/lectify/tempo/api/v2/traces/" + "a" * 32
            payload = viewer.get(endpoint, headers={**bearer, "Accept": PROTOBUF})
            assert payload.status_code == 200
            assert payload.headers["content-type"] == PROTOBUF
            assert payload.content == b"\x0a\x00"
            assert viewer.get(DATASOURCES + "/infrastructure" + suffix, headers=bearer).status_code == 403
            assert viewer.get(DATASOURCES + "/other" + suffix, headers=bearer).status_code == 403
            assert admin.delete("/api/v1/memberships/" + grant.json()["id"]).status_code == 204
            assert viewer.get(DATASOURCES + "/lectify" + suffix, headers=bearer).status_code == 403
            assert viewer.delete("/api/v1/session").status_code == 204
            assert viewer.get(FLOW + "/userinfo", headers=bearer).status_code == 401
    finally:
        runtime.close()


def test_grafana_query_upstream_is_fixed_and_read_only():
    import pytest

    assert query_target("/read/grafana/loki/loki/api/v1/labels")[0:2] == ("loki", 3100)
    assert query_target("/read/grafana/tempo/api/search?limit=10")[0:2] == ("tempo", 3200)
    trace = "/read/grafana/tempo/api/v2/traces/" + "a" * 32
    assert query_media_type(trace, PROTOBUF) == PROTOBUF
    assert query_media_type(trace, JSON) == JSON
    echo = "/read/grafana/tempo/api/echo"
    assert query_target(echo) == ("tempo", 3200, "/api/echo")
    assert query_target("/read/grafana/tempo/api/status/buildinfo") == ("tempo", 3200, "/api/status/buildinfo")
    assert query_media_type(echo, "*/*") == TEXT
    assert query_media_type("/read/grafana/tempo/api/search", PROTOBUF) == JSON
    for value in (
        "/read/grafana/prometheus/api/v1/admin/tsdb/delete_series",
        "/read/grafana/loki/loki/api/v1/push",
        "/read/grafana/tempo/api/v2/../admin",
    ):
        with pytest.raises(ValueError):
            query_target(value)


def test_sync_preserves_file_provisioning_ownership():
    import httpx
    from platform_backend.modules.observability.grafana import Grafana
    calls=[]
    def respond(request):
        calls.append((request.method, request.url.path))
        if request.method == 'GET':
            return httpx.Response(200,json={'meta':{'provisioned':True}}) if request.url.path.endswith('/fixed') else httpx.Response(404,json={'message':'not found'})
        return httpx.Response(200,json={'status':'success'})
    with httpx.Client(base_url='https://grafana.test',transport=httpx.MockTransport(respond)) as client:
        Grafana(None,None,None,None,None).sync_dashboards(client,1,[{'uid':'fixed'},{'uid':'api-managed'}])
    assert calls == [('GET','/api/dashboards/uid/fixed'),('GET','/api/dashboards/uid/api-managed'),('POST','/api/dashboards/db')]
