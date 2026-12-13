from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from platform_backend.modules.observability.dashboards import project_dashboards, project_variables
from platform_backend.modules.observability.grafana import DATASOURCES, PROJECT_SOURCES, Grafana
from platform_backend.modules.observability.monitoring_repository import MonitoringRepository
from platform_backend.modules.observability.otlp_gateway import query_target
from platform_backend.modules.vps.tests.support import store

from .test_available_site import ha_zone


def test_platform_service_and_log_variables_include_scoped_red_and_container_series():
    overview, logs, traces = project_dashboards(
        SimpleNamespace(name="Platform", slug="renamed-control-plane"), include_control_plane=True,
    )
    assert overview["templating"] == logs["templating"]
    assert "templating" not in traces
    variables = {variable["name"]: variable for variable in overview["templating"]["list"]}
    assert list(variables) == ["application", "environment", "service"]
    scoped_series = (
        '__name__=~"probe_success|container_memory_usage_total|http_server_request_duration_count",'
        'application!="",platform_application_id!="",platform_environment!="",platform_environment_id!=""'
    )
    for variable in variables.values():
        assert scoped_series in variable["query"]
        assert variable["datasource"] == {"type": "prometheus", "uid": "platform-prometheus"}
        assert variable["includeAll"] and variable["allValue"] == ".*"

    app_query = variables["application"]["query"]
    assert app_query == 'query_result(count by (application,platform_application_id) ({' + scoped_series + '}))'
    assert '(?<value>[^\"]+)' in variables["application"]["regex"]
    env_query = variables["environment"]["query"]
    assert 'platform_application_id=~"$application"' in env_query
    assert '(?<value>[^\"]+)' in variables["environment"]["regex"]
    service_query = variables["service"]["query"]
    assert service_query == (
        'label_values({' + scoped_series + ',service_name!="",platform_application_id=~"$application",'
        'platform_environment_id=~"$environment"},service_name)'
    )

    params = {"query": app_query.removeprefix("query_result(").removesuffix(")")}
    service, port, path = query_target("/read/grafana/prometheus/api/v1/query?" + urlencode(params))
    assert (service, port, urlsplit(path).path) == ("mimir", 9009, "/prometheus/api/v1/query")
    assert parse_qs(urlsplit(path).query) == {key: [value] for key, value in params.items()}
    selector = service_query.removeprefix("label_values(").removesuffix(",service_name)")
    service, port, path = query_target(
        "/read/grafana/prometheus/api/v1/label/service_name/values?" + urlencode({"match[]": selector}),
    )
    assert (service, port, urlsplit(path).path) == ("mimir", 9009, "/prometheus/api/v1/label/service_name/values")
    assert parse_qs(urlsplit(path).query) == {"match[]": [selector]}


@pytest.mark.parametrize("slug", ["ordinary-project", "flowline", "vpn", "platform"])
def test_other_project_dashboard_keeps_existing_probe_based_selectors(slug):
    overview, logs, *_ = project_dashboards(SimpleNamespace(name="Ordinary", slug=slug))
    assert overview["templating"] == logs["templating"] == project_variables()
    variables = {variable["name"]: variable["query"] for variable in overview["templating"]["list"]}
    assert variables["application"] == "query_result(count by (application,platform_application_id) (probe_success))"
    assert 'probe_success{platform_application_id=~"$application"}' in variables["environment"]
    assert variables["service"].startswith('label_values({__name__=~"probe_success|container_memory_usage_total",')


@pytest.mark.parametrize("configured_zone", ["current", "other", None])
def test_grafana_provisions_control_plane_variables_only_for_its_zones_configured_project(
    store, monkeypatch, configured_zone,
):
    repository, zone, _ = ha_zone(store)
    core = SimpleNamespace(id="prj_core", slug="renamed-core", name="Core project")
    other = SimpleNamespace(id="prj_other", slug="platform", name="Other project")
    if configured_zone:
        monitoring_zone = zone
        if configured_zone == "other":
            monitoring_zone = zone.model_copy(update={"id": "obs_other", "name": "Other zone"})
            repository.create(monitoring_zone, {"primary": store.host("vps_one")})
        MonitoringRepository(store).save(monitoring_zone.id, "vps_one", core.id, 0, "synthetic-only", "1")
    grafana = Grafana(SimpleNamespace(repository=repository), SimpleNamespace(client_secret="synthetic-only"),
                      "https://platform.example", "https://grafana.example", zone.name)
    monkeypatch.setattr(grafana, "projects", lambda _: [core, other])
    sources, written = {}, {}
    orgs = {2: "Platform " + core.id, 3: "Platform " + other.id}
    sso = {}

    def request(_client, method, path, body=None, *, headers=None):
        if (method, path) == ("GET", "/api/orgs"):
            return [{"name": name, "id": org} for org, name in orgs.items()]
        if method == "PUT" and path.startswith("/api/orgs/"):
            orgs[int(path.rsplit("/", 1)[1])] = body["name"]
            return
        if (method, path) == ("GET", "/api/datasources"):
            scope = {"2": core.id, "3": other.id}[headers["X-Grafana-Org-Id"]]
            return [{"uid": "platform-" + signal, "type": signal,
                     "url": f"https://platform.example{DATASOURCES}/{scope}/{signal}",
                     "jsonData": {"oauthPassThru": True}} for signal, _ in PROJECT_SOURCES]
        assert path == "/api/v1/sso-settings/generic_oauth"
        if method == "GET":
            return {"settings": sso.copy()}
        mapping = body["settings"]["orgMapping"].split()
        assert f"{core.id}:2:Viewer" in mapping and f"{other.id}:3:Viewer" in mapping
        sso.update(body["settings"])

    monkeypatch.setattr(grafana, "request", request)
    monkeypatch.setattr(grafana, "sync_sources", lambda _client, org, scope, **_: sources.update({org: scope}))
    monkeypatch.setattr(grafana, "sync_dashboards", lambda _client, org, boards: written.update({org: boards}))
    grafana.sync_organizations(object(), zone, "https://platform.example/oauth", dashboards=True)
    assert sources == {1: "infrastructure", 2: core.id, 3: other.id}
    assert written[2] == project_dashboards(core, include_control_plane=configured_zone == "current")
    assert written[3] == project_dashboards(other)

    def unexpected_monitoring_lookup(*args):
        pytest.fail("Existing dashboard login must not fetch monitoring config")

    monkeypatch.setattr(MonitoringRepository, "get", unexpected_monitoring_lookup)
    written.clear()
    grafana.sync_organizations(object(), zone, "https://platform.example/oauth")
    assert written == {}
