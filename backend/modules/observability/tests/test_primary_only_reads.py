"""Primary-only reads for explicitly selected tenants, using synthetic sites."""
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from platform_backend.api.auth.grafana import create_router
from platform_backend.common.errors import DomainError
from platform_backend.modules.observability.active_alerts import read_active_alerts
from platform_backend.modules.observability.grafana import DATASOURCES
from platform_backend.modules.observability.metrics_gateway import INCOMPLETE_WARNING, READ_MODE_HEADER
from platform_backend.modules.observability.otlp_gateway import INFRASTRUCTURE_SCOPE
from platform_backend.modules.observability.project_queries import ProjectQueries
from platform_backend.settings import Settings

ZONE = "obs_" + "1" * 32
OTHER_ZONE = "obs_" + "2" * 32
PROJECT = "prj_" + "3" * 32
OTHER = "prj_" + "4" * 32
ENV = "PLATFORM_OBSERVABILITY_PRIMARY_ONLY_READS"
SCOPE = f"{ZONE}/{PROJECT}"
EMPTY = {"status": "success", "data": {"resultType": "vector", "result": []}}
MARKED = {**EMPTY, "warnings": [INCOMPLETE_WARNING]}
AVAILABLE = {READ_MODE_HEADER: "available"}
PRIMARY = {"id": 1, "site": "primary", "mesh_ip": "10.77.0.1", "job_id": "job1"}
RECOVERY = {"id": 2, "site": "recovery", "mesh_ip": "10.77.0.5", "job_id": "job2"}
SITES = (RECOVERY, PRIMARY)


def build(serve, *, scope=SCOPE, sites=SITES, sidecars=SITES):
    settings = Settings.load({ENV: scope})
    repository = SimpleNamespace(
        store=SimpleNamespace(config=settings),
        deployment_records=lambda zone: sites,
        applied_version=lambda row, job: row.get("version", 26),
        signing_key=lambda zone: bytes(32).hex(),
    )
    zones = SimpleNamespace(repository=repository, job_lookup=lambda job: job,
                            assignment=lambda actor, project: SimpleNamespace(zoneId=ZONE))
    return ProjectQueries(
        zones, lambda **kw: httpx.Client(transport=httpx.MockTransport(serve)),
        metrics_sidecars=frozenset((zone, site["id"], site["mesh_ip"])
                                   for zone in (ZONE, OTHER_ZONE) for site in sidecars),
    )


@pytest.mark.parametrize("spec", [
    "*", PROJECT, f"{ZONE}/*", f"{ZONE}/", f"{ZONE}/platform:infrastructure",
    f"{ZONE}/prj_123", f"*/{PROJECT}", SCOPE + ",", f"{SCOPE},{SCOPE}",
])
def test_invalid_scope_cannot_widen_policy(spec):
    with pytest.raises(ValueError, match=ENV):
        Settings.load({ENV: spec})


@pytest.mark.parametrize("route", [
    "metrics", "grafana/prometheus/api/v1/query", "grafana/loki/loki/api/v1/query_range",
    "grafana/tempo/api/search",
])
def test_strict_primary_failure_cannot_turn_into_empty_success(route):
    calls = []

    def serve(request):
        calls.append(request.url.port)
        return httpx.Response(503) if request.url.port == 30001 else httpx.Response(200, json=EMPTY)

    with pytest.raises(DomainError, match="query is unavailable"):
        build(serve).query_zone(ZONE, PROJECT, route, {"query": "up"})
    assert calls == [30001]


@pytest.mark.parametrize("headers,body", [({}, EMPTY), (AVAILABLE, MARKED), (AVAILABLE, EMPTY), ({}, MARKED)])
def test_native_alerts_never_use_incomplete_dashboard_data(headers, body):
    calls = []

    def serve(request):
        calls.append(request.url.port)
        return httpx.Response(200, headers=headers, json=body)

    q = build(serve, scope=f"{SCOPE}, {ZONE}/infrastructure")
    for args in ({"project_id": PROJECT}, {"host_id": "vps_demo"}):
        if headers or body is MARKED:
            with pytest.raises(DomainError, match="query is unavailable"):
                read_active_alerts(q, ZONE, **args)
        else:
            assert read_active_alerts(q, ZONE, **args) == []
    assert calls == [30001, 30001]


@pytest.mark.parametrize("sites", [(RECOVERY,), (RECOVERY, dict(PRIMARY, version=0)), (PRIMARY, PRIMARY)])
@pytest.mark.parametrize("available", [True, False])
def test_missing_unapplied_or_ambiguous_primary_cannot_promote_recovery(sites, available):
    q = build(lambda _: pytest.fail("unexpected request"), sites=sites)
    with pytest.raises(DomainError) as error:
        q.query_zone(ZONE, PROJECT, "grafana/prometheus/api/v1/labels", [], available=available)
    assert error.value.code == "unavailable"


def test_matching_primary_sidecar_is_required_for_available():
    q = build(lambda _: pytest.fail("unexpected request"), sidecars=(RECOVERY,))
    with pytest.raises(DomainError, match="not enabled"):
        q.query_zone(ZONE, PROJECT, "grafana/prometheus/api/v1/labels", [], available=True)


@pytest.mark.parametrize("scope,zone,tenant", [
    ("", ZONE, PROJECT), (SCOPE, OTHER_ZONE, PROJECT), (SCOPE, ZONE, OTHER),
    (SCOPE, ZONE, INFRASTRUCTURE_SCOPE),
])
@pytest.mark.parametrize("available", [True, False])
def test_unselected_sites_and_tenants_retain_failover(scope, zone, tenant, available):
    calls = []

    def serve(request):
        calls.append(request.url.port)
        if request.url.host == PRIMARY["mesh_ip"]:
            raise httpx.ConnectError("fixture offline")
        return httpx.Response(200, headers=AVAILABLE, json=MARKED) if available else httpx.Response(200, json=EMPTY)

    value = build(serve, scope=scope).query_zone(zone, tenant, "grafana/prometheus/api/v1/labels", [], available=available)
    assert value == (MARKED if available else EMPTY)
    assert calls == ([45001, 45002] if available else [30001, 30002])


def test_grafana_available_keeps_warning_while_strict_and_unverified_stay_closed():
    calls = []

    def serve(request):
        calls.append(request.url.port)
        if request.url.port == 30001:
            return httpx.Response(503)
        if request.url.port == 45001:
            return httpx.Response(200, headers=AVAILABLE, json=MARKED if len(calls) == 2 else EMPTY)
        return httpx.Response(200, headers=AVAILABLE, json=MARKED)

    q = build(serve)
    grafana = SimpleNamespace(
        zone=lambda: SimpleNamespace(id=ZONE), zones=q.zones,
        metrics_sidecar_zones={ZONE}, available_metrics_scopes={PROJECT},
    )
    app = FastAPI()

    @app.middleware("http")
    async def principal(request, call_next):
        request.state.principal = object()
        return await call_next(request)

    app.include_router(create_router(grafana, None, q))
    source = f"{DATASOURCES}/{PROJECT}/prometheus"
    with TestClient(app) as client:
        with pytest.raises(DomainError, match="query is unavailable"):
            client.get(source + "/api/v1/query?query=up")
        response = client.get(source + "-available/api/v1/query?query=up")
        assert response.status_code == 200 and response.json() == MARKED
        with pytest.raises(DomainError, match="query is unavailable"):
            client.get(source + "-available/api/v1/query?query=up")
    assert calls == [30001, 45001, 45001]
