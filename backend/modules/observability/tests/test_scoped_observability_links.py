import json
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.grafana import CLIENT_ID, FLOW
from platform_backend.modules.observability import grafana_links
from platform_backend.modules.observability.active_alerts import ActiveAlerts, read_active_alerts
from platform_backend.modules.observability.dashboards import INFRASTRUCTURE_DASHBOARDS, available_dashboard
from platform_backend.modules.observability.grafana import DATASOURCES, Grafana, SSO_SETTINGS
from platform_backend.modules.observability.host_samples import MAX_FILESYSTEMS, PERSISTENT_FILESYSTEM_TYPES
from platform_backend.modules.observability.otlp_gateway import INFRASTRUCTURE_SCOPE
from platform_vps_worker.monitoring_bundle import alert_rules
from platform_vps_worker.observability_bundle import render_bundle
from platform_vps_worker.observability_collector import render_collector


class Catalog:
    def one(self, kind, key):
        if kind == "services":
            return SimpleNamespace(applicationId="app-for-" + key)
        assert kind == "applications"
        return SimpleNamespace(projectId="prj-other" if key.endswith("foreign") else "prj-first")


class Zones:
    projects = Catalog()

    def assignment(self, actor, project):
        actor.require("observability.read", [project])
        return SimpleNamespace(zoneId="obs-first")

    def grafana_credentials(self, actor, zone, site):
        assert zone == "obs-first"
        return {"url": f"http://{site}.test", "username": "test", "password": "fixture"}


class Actor:
    def __init__(self, permissions):
        self.permissions = permissions

    def require(self, permission, scope=None):
        if permission not in self.permissions:
            raise DomainError("forbidden", "Insufficient access")


def explore_fixture(monkeypatch, recovery_org=8, *, foreign_source=False):
    grafana = Grafana(Zones(), None, "https://platform.test", "https://grafana.test", "Test")
    monkeypatch.setattr(grafana, "zone", lambda: SimpleNamespace(id="obs-first", recovery=True))
    calls = []

    @contextmanager
    def client(**kwargs):
        yield SimpleNamespace()

    def request(client, method, path, *, headers=None, allow_not_found=False):
        calls.append((client.base_url.host, method, path))
        assert method == "GET"
        org = 8 if client.base_url.host == "primary.test" else recovery_org
        if path == SSO_SETTINGS:
            return {"settings": {"clientId": CLIENT_ID, "apiUrl": "https://platform.test" + FLOW + "/userinfo",
                                 "orgAttributePath": "organizations", "orgMapping": f"prj-first:{org}:Viewer"}}
        if path == "/api/dashboards/uid/platform-vps":
            assert allow_not_found and headers == {"X-Grafana-Org-Id": "1"}
            return {"meta": {"provisioned": True}, "dashboard": {
                **available_dashboard(INFRASTRUCTURE_DASHBOARDS[0]), "id": 12, "version": 2,
            }}
        assert path == "/api/datasources" and headers == {"X-Grafana-Org-Id": str(org)}
        return [{"uid": "platform-" + signal, "type": signal, "jsonData": {"oauthPassThru": True},
                 "url": "https://platform.test" + DATASOURCES + "/" + (
                     "prj-other" if foreign_source and signal == "tempo" else "prj-first"
                 ) + "/" + signal} for signal in ("prometheus", "loki", "tempo")]

    monkeypatch.setattr(grafana_links, "create_http_client", client)
    monkeypatch.setattr(grafana, "request", request)
    return grafana, calls


def test_explore_links_bind_project_and_service_on_both_replicas(monkeypatch):
    grafana, calls = explore_fixture(monkeypatch)
    result = grafana_links.project_explore(grafana, Actor({"observability.read"}), "prj-first", "svc-first")
    assert result["orgId"] == 8 and len(calls) == 4
    expressions = {}
    for signal, url in result["explore"].items():
        parsed = urlsplit(url)
        assert (parsed.hostname, parsed.path) == ("grafana.test", "/explore")
        params = parse_qs(parsed.query)
        assert params["orgId"] == ["8"] and params["schemaVersion"] == ["1"]
        query, = json.loads(params["panes"][0])["left"]["queries"]
        expressions[signal] = query.get("expr", query.get("query"))
    assert 'platform_project_id="prj-first",platform_service_id="svc-first"' in expressions["metrics"]
    assert expressions["logs"] == '{service_name=~".+"} | platform_project_id="prj-first" | platform_service_id="svc-first"'
    assert expressions["traces"] == '{ resource.platform.project.id = "prj-first" && resource.platform.service.id = "svc-first" }'


def test_explore_denies_foreign_service_or_missing_right_before_grafana(monkeypatch):
    grafana, calls = explore_fixture(monkeypatch)
    with pytest.raises(DomainError, match="does not belong"):
        grafana_links.project_explore(grafana, Actor({"observability.read"}), "prj-first", "svc-foreign")
    with pytest.raises(DomainError, match="Insufficient access"):
        grafana_links.project_explore(grafana, Actor(set()), "prj-first")
    assert calls == []


def test_project_explore_includes_project_tagged_core_metrics_without_service_id(monkeypatch):
    grafana, _ = explore_fixture(monkeypatch)
    url = grafana_links.project_explore(grafana, Actor({"observability.read"}), "prj-first")["explore"]["metrics"]
    query, = json.loads(parse_qs(urlsplit(url).query)["panes"][0])["left"]["queries"]
    assert 'platform_project_id="prj-first"' in query["expr"] and 'platform_service_id' not in query["expr"]


@pytest.mark.parametrize("recovery_org,foreign_source,message", [
    (6, False, "differ between replicas"), (8, True, "sources cannot be verified"),
])
def test_explore_fails_closed_for_wrong_replica_org_or_datasource(monkeypatch, recovery_org, foreign_source, message):
    grafana, _ = explore_fixture(monkeypatch, recovery_org, foreign_source=foreign_source)
    with pytest.raises(DomainError, match=message):
        grafana_links.project_explore(grafana, Actor({"observability.read"}), "prj-first")


def bound_ingress(monkeypatch, grafana):
    primary = SimpleNamespace(vpsId="vps-a", site="primary", grafanaUrl="http://primary.test")
    # The fixture has no default proxy port. Keep the explicit live-style port
    # in both the placement and the private Grafana address.
    primary.grafanaUrl += ":19001"
    original_credentials = grafana.zones.grafana_credentials

    def credentials(actor, zone, site):
        value = original_credentials(actor, zone, site)
        return {**value, "url": value["url"] + ":19001"}

    monkeypatch.setattr(grafana.zones, "grafana_credentials", credentials)
    monkeypatch.setattr(grafana.zones, "deployments", lambda *_: [primary], raising=False)
    monkeypatch.setattr(grafana, "zone", lambda: SimpleNamespace(id="obs-first", recovery=True, primary=primary))
    route = SimpleNamespace(hostname="grafana.test", pathPrefix="/", tls="automatic", stripPrefix=False, backendPoolId="grafana")
    backend = SimpleNamespace(id="grafana", replicas=[SimpleNamespace(vpsId="vps-a", port=19001, state="ready", backup=False)])
    nodes = [SimpleNamespace(vpsId=host, desiredRevision=2, appliedRevision=2, status="succeeded", enabled=True,
                            runtimeStatus="running", certificates=[{"hostname": "grafana.test", "status": "ready"}])
             for host in ("edge-a", "edge-b")]
    pool = SimpleNamespace(id="edge", revision=2, spec=SimpleNamespace(routes=[route], backends=[backend], nodes=nodes))
    return SimpleNamespace(all=lambda: [pool], deployments=lambda _: nodes), backend, nodes


def test_proven_primary_only_origin_uses_primary_org_without_querying_recovery(monkeypatch):
    grafana, calls = explore_fixture(monkeypatch, recovery_org=6)
    traffic, _, _ = bound_ingress(monkeypatch, grafana)
    result = grafana_links.project_explore(grafana, Actor({"observability.read"}), "prj-first", traffic=traffic)
    assert result["orgId"] == 8 and {site for site, _, _ in calls} == {"primary.test"}


@pytest.mark.parametrize("drift", ["backup", "revision", "runtime", "certificate"])
def test_origin_with_ambiguous_live_routing_does_not_use_primary_only(monkeypatch, drift):
    grafana, _ = explore_fixture(monkeypatch, recovery_org=6)
    traffic, backend, nodes = bound_ingress(monkeypatch, grafana)
    if drift == "backup":
        backend.replicas.append(SimpleNamespace(vpsId="vps-b", port=19002, state="ready", backup=True))
    elif drift == "revision":
        nodes[1].appliedRevision = 1
    elif drift == "runtime":
        nodes[1].runtimeStatus = "stale"
    else:
        nodes[1].certificates.clear()
    with pytest.raises(DomainError, match="differ between replicas"):
        grafana_links.project_explore(grafana, Actor({"observability.read"}), "prj-first", traffic=traffic)


def test_route_change_during_resolution_blocks_link(monkeypatch):
    grafana, _ = explore_fixture(monkeypatch, recovery_org=6)
    traffic, _, nodes = bound_ingress(monkeypatch, grafana)
    lookup = grafana_links.confirmed_org

    def site_lookup(*args):
        org = lookup(*args)
        nodes[1].appliedRevision = 1
        return org

    monkeypatch.setattr(grafana_links, "confirmed_org", site_lookup)
    with pytest.raises(DomainError, match="changed while resolving"):
        grafana_links.project_explore(grafana, Actor({"observability.read"}), "prj-first", traffic=traffic)


def alert(name, *, project="prj-first", service="svc-first", severity="warning", state="firing", replica="primary", host="vps-a", stamp=100):
    return {"metric": {
        "alertname": name, "severity": severity, "alertstate": state, "monitoring_replica": replica,
        "platform_project_id": project, "platform_service_id": service, "platform_vps_id": host,
    }, "value": [200, str(stamp)]}


def metrics_response(*rows):
    return {"status": "success", "data": {"resultType": "vector", "result": list(rows)}}


def test_active_project_limits_prioritizes_deduplicates_and_preserves_observed_time():
    def read(zone, tenant, route, params):
        assert (zone, tenant, route) == ("obs-first", "prj-first", "metrics")
        assert params["query"] == ('timestamp(ALERTS{platform_project_id="prj-first",platform_service_id="svc-first",'
                                   'alertstate="firing",severity=~"critical|warning"})')
        return metrics_response(
            alert("Critical", severity="critical", stamp=102),
            alert("Critical", severity="critical", replica="recovery", stamp=104),
            alert("Wrong", project="prj-other"), alert("OtherService", service="svc-two"),
            alert("Resolved", state="resolved"), alert("Pending", state="pending", severity="critical"),
            alert("Info", severity="info", stamp=200), alert("Unknown", severity="unsupported", stamp=200),
            *(alert(f"Warning{n}", stamp=101+n) for n in range(7)),
        )

    queries = SimpleNamespace(zones=Zones(), query_zone=read)
    active = ActiveAlerts(queries, None).project(Actor({"observability.read"}), "prj-first", "svc-first")
    assert [row.name for row in active] == ["Warning6", "Warning5", "Warning4", "Critical", "Warning3"]
    assert active[3].observedAt.timestamp() == 104 and active[3].firedAt is None
    assert parse_qs(urlsplit(active[0].href).query) == {"alert": [active[0].id], "serviceId": ["svc-first"]}
    assert len(read_active_alerts(queries, "obs-first", project_id="prj-first", service_id="svc-first")) == 8


def test_host_link_and_alerts_use_authorized_vps_without_project_labels(monkeypatch):
    grafana, _ = explore_fixture(monkeypatch)
    permissions = {"vps.read", "vps.metrics.read", "observability.zone.read"}

    def authorized_zone(actor, host):
        assert host == "vps-a"
        actor.require("vps.read")
        actor.require("vps.metrics.read")
        return "obs-first"

    def read(zone, tenant, route, params):
        assert (zone, tenant, route) == ("obs-first", INFRASTRUCTURE_SCOPE, "metrics")
        assert 'platform_vps_id="vps-a",platform_project_id=""' in params["query"]
        return metrics_response(alert("VPSHighCPU", project="", service=""),
                                alert("VPSHighCPU", project="prj-other"),
                                alert("VPSHighCPU", project="", host="vps-b"),
                                alert("ServiceUnavailable", project="", service=""))

    host_metrics = SimpleNamespace(authorized_zone=authorized_zone)
    with pytest.raises(DomainError, match="Insufficient access"):
        grafana_links.vps_dashboard(grafana, host_metrics, Actor(permissions - {"observability.zone.read"}), "vps-a")
    link = grafana_links.vps_dashboard(grafana, host_metrics, Actor(permissions), "vps-a")["href"]
    assert parse_qs(urlsplit(link).query) == {"orgId": ["1"], "var-vps": ["vps-a"]}
    row, = ActiveAlerts(SimpleNamespace(query_zone=read), host_metrics).host(Actor(permissions), "vps-a")
    assert row.vpsId == "vps-a" and row.projectId is None and row.name == "VPSHighCPU"
    assert urlsplit(row.href).path == "/vps/vps-a/metrics"


@pytest.mark.parametrize("drift", ["missing_variable", "unscoped_panel"])
def test_host_link_fails_closed_when_public_dashboard_is_still_unscoped(monkeypatch, drift):
    grafana, calls = explore_fixture(monkeypatch)
    traffic, _, _ = bound_ingress(monkeypatch, grafana)
    request = grafana.request

    def old_dashboard(client, method, path, **kwargs):
        response = deepcopy(request(client, method, path, **kwargs))
        if drift == "missing_variable":
            del response["dashboard"]["templating"]
        else:
            response["dashboard"]["panels"][0]["targets"][0]["expr"] = "system_cpu_time"
        return response

    monkeypatch.setattr(grafana, "request", old_dashboard)
    host_metrics = SimpleNamespace(authorized_zone=lambda actor, host: "obs-first")
    with pytest.raises(DomainError, match="has not been applied"):
        grafana_links.vps_dashboard(grafana, host_metrics, Actor({"observability.zone.read"}), "vps-a", traffic=traffic)
    assert calls == [("primary.test", "GET", "/api/dashboards/uid/platform-vps")]


@pytest.mark.parametrize("origin,uid", [(None, "infrastructure-mimir"), ("https://grafana.test", "platform-prometheus")])
def test_file_render_uses_same_datasource_for_vps_selector_and_panels(origin, uid):
    files = render_bundle("10.77.0.5", 19002, "fixture", 30002, "00" * 32, grafana_url=origin)
    result = json.loads(files["platform-vps.json"])
    assert result["templating"]["list"][0]["datasource"]["uid"] == uid
    assert all(panel["datasource"]["uid"] == uid for panel in result["panels"])


def test_pressure_rules_replace_existing_names_and_prefer_one_complete_series_per_host():
    rules = alert_rules()["groups"][0]["rules"]
    by_name = {rule["alert"]: rule for rule in rules}
    assert len(by_name) == len(rules)
    for name in ("VPSHighCPU", "VPSHighMemory", "VPSDiskAlmostFull"):
        expression = by_name[name]["expr"]
        assert "topk by (platform_vps_id) (1, " in expression and expression.endswith(" > 0.80")
        assert 'platform_vps_id!=""' in expression
        assert 'platform_collection_transport="icmp"' in expression and 'platform_collection_transport!="icmp"' in expression
        assert " or on (platform_vps_id) " in expression
        assert by_name[name]["labels"] == {"severity": "critical"}
    assert 'state=~"used|free|buffered|cached"' in by_name["VPSHighMemory"]["expr"]
    disk = by_name["VPSDiskAlmostFull"]["expr"]
    assert 'mountpoint!="",mountpoint!="/",device!="",type=~"' in disk
    assert 'topk by (platform_vps_id,device)' in disk and 'unless on (platform_vps_id,device)' in disk
    assert f'topk by (platform_vps_id) ({MAX_FILESYSTEMS - 1},' in disk
    assert 'or on (platform_vps_id,device)' in disk and 'unless on (platform_vps_id,mountpoint)' in disk
    assert 'tmpfs' not in disk and 'overlay' not in disk
    assert [by_name[name]["for"] for name in ("VPSHighCPU", "VPSHighMemory", "VPSDiskAlmostFull")] == ["15m", "10m", "10m"]


def test_otel_collects_persistent_filesystems_with_existing_batch_bound():
    _, raw = render_collector("00" * 32, "vps-fixture", "10.77.0.5", 30002, 43190)
    config = json.loads(raw)
    filesystem = config["receivers"]["hostmetrics"]["scrapers"]["filesystem"]
    assert filesystem == {"include_fs_types": {"fs_types": list(PERSISTENT_FILESYSTEM_TYPES), "match_type": "strict"}}
    assert {"tmpfs", "devtmpfs", "overlay", "squashfs", "proc", "sysfs", "nfs"}.isdisjoint(PERSISTENT_FILESYSTEM_TYPES)
    assert 'attributes["mountpoint"] != "/"' not in json.dumps(config["processors"]["filter/host_metrics"])
    assert config["processors"]["batch"]["send_batch_max_size"] == 128


@pytest.mark.parametrize("org", [8, 9])
def test_admin_pair_is_scoped_to_same_org(monkeypatch, org):
    grafana, _ = explore_fixture(monkeypatch)
    original = grafana.request

    def request(*args, **kwargs):
        result = original(*args, **kwargs)
        if "settings" in result:
            result["settings"]["orgMapping"] += f" platform-admin-prj-first:{org}:Admin"
        return result

    monkeypatch.setattr(grafana, "request", request)
    client = SimpleNamespace(base_url=SimpleNamespace(host="primary.test"))
    if org == 8:
        assert grafana_links.confirmed_org(grafana, client, "prj-first") == 8
    else:
        with pytest.raises(DomainError):
            grafana_links.confirmed_org(grafana, client, "prj-first")
