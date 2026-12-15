"""Deep links which keep their tenant on the shared Grafana origin."""

import json
from contextlib import contextmanager
from urllib.parse import urlencode, urlsplit

import httpx

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.http import create_http_client
from platform_backend.modules.identity.grafana import CLIENT_ID, FLOW

from .active_alerts import project_scope
from .dashboards import INFRASTRUCTURE_DASHBOARDS, available_dashboard
from .grafana import SSO_SETTINGS, SYSTEM, admin_scope


def confirmed_org(grafana, client, scope):
    settings = grafana.request(client, "GET", SSO_SETTINGS).get("settings", {})
    if (settings.get("clientId") != CLIENT_ID or settings.get("apiUrl") != grafana.platform_url + FLOW + "/userinfo"
            or settings.get("orgAttributePath") != "organizations"):
        raise DomainError("upstream_unavailable", "Grafana project mapping cannot be verified")
    entries = [item.split(":") for item in (settings.get("orgMapping") or "").split()]
    mapped = [(org, role) for owner, org, role in (parts for parts in entries if len(parts) == 3) if owner == scope]
    if len(mapped) != 1 or mapped[0][1] != "Viewer":
        raise DomainError("upstream_unavailable", "Grafana project mapping cannot be verified")
    org = mapped[0][0]
    if not org.isascii() or not org.isdecimal() or len(org) > 19 or org.startswith("0"):
        raise DomainError("upstream_unavailable", "Grafana project mapping cannot be verified")
    org = int(org)
    admin = admin_scope(scope)
    for parts in entries:
        if len(parts) == 3 and parts[0] == admin and parts != [admin, str(org), "Admin"]:
            raise DomainError("upstream_unavailable", "Invalid Grafana administrator mapping")
    if org <= 1 or any(len(parts) == 3 and parts[0] not in {scope, admin} and parts[1] == str(org) for parts in entries):
        raise DomainError("upstream_unavailable", "Grafana project mapping conflicts with another scope")
    sources = grafana.request(client, "GET", "/api/datasources", headers={"X-Grafana-Org-Id": str(org)})
    observed, confirmed = grafana.organization_source_scopes(sources)
    if observed != {scope} or confirmed != scope:
        raise DomainError("upstream_unavailable", "Grafana project sources cannot be verified")
    return org


def primary_ingress_revision(grafana, zone, traffic):
    """Prove this origin's only applied backend is the accepted primary Grafana."""
    if traffic is None:
        return None
    origin = urlsplit(grafana.url)
    if origin.scheme != "https" or not origin.hostname or origin.path not in ("", "/"):
        return None
    matches = [(pool, route) for pool in traffic.all() for route in pool.spec.routes
               if route.hostname == origin.hostname]
    if len(matches) != 1:
        return None
    pool, route = matches[0]
    if route.pathPrefix != "/" or route.tls != "automatic" or route.stripPrefix:
        return None
    backend = next((backend for backend in pool.spec.backends if backend.id == route.backendPoolId), None)
    if backend is None or len(backend.replicas) != 1:
        return None
    replica = backend.replicas[0]
    primary = next((row for row in grafana.zones.deployments(SYSTEM, zone.id) if row.site == "primary"), None)
    if (primary is None or not primary.grafanaUrl or primary.vpsId != zone.primary.vpsId
            or replica.vpsId != primary.vpsId or replica.port != urlsplit(primary.grafanaUrl).port
            or replica.state != "ready" or replica.backup):
        return None
    placements = traffic.deployments(pool.id)
    desired = {node.vpsId for node in pool.spec.nodes}
    if not desired or {node.vpsId for node in placements} != desired:
        return None
    if any(not node.enabled or node.desiredRevision != pool.revision or node.appliedRevision != pool.revision
           or node.status != "succeeded" or node.runtimeStatus != "running"
           or not any(cert.get("hostname") == origin.hostname and cert.get("status") == "ready"
                      for cert in node.certificates) for node in placements):
        return None
    return pool.id, pool.revision, primary.grafanaUrl


@contextmanager
def site_client(grafana, zone, site, ingress):
    try:
        site_access = grafana.zones.grafana_credentials(SYSTEM, zone.id, site)
        if ingress is not None and site_access["url"] != ingress[2]:
            raise DomainError("conflict", "Grafana primary site changed while resolving the link")
        with create_http_client(timeout=5, connect_timeout=1) as client:
            client.base_url = httpx.URL(site_access["url"])
            client.auth = site_access["username"], site_access["password"]
            yield client
    except httpx.HTTPError:
        raise DomainError("upstream_unavailable", "Grafana public link cannot be verified") from None


def public_sites(zone, ingress):
    return ("primary", "recovery") if zone.recovery and ingress is None else ("primary",)


def verify_ingress(grafana, zone, traffic, ingress):
    if ingress is not None and primary_ingress_revision(grafana, zone, traffic) != ingress:
        raise DomainError("conflict", "Grafana public route changed while resolving the link")


def stable_project_org(grafana, zone, scope, traffic=None):
    ingress = primary_ingress_revision(grafana, zone, traffic)
    orgs = set()
    for site in public_sites(zone, ingress):
        with site_client(grafana, zone, site, ingress) as client:
            orgs.add(confirmed_org(grafana, client, scope))
    if len(orgs) != 1:
        # A numeric ID is local to a Grafana SQLite database. A link using one
        # site's ID can select a different tenant after public failover.
        raise DomainError("conflict", "Grafana project organization IDs differ between replicas")
    verify_ingress(grafana, zone, traffic, ingress)
    return orgs.pop()


def explore_url(origin, org, datasource, query):
    pane = {"datasource": datasource["uid"], "queries": [
        {"refId": "A", "datasource": datasource, **query},
    ], "range": {"from": "now-1h", "to": "now"}}
    return origin + "/explore?" + urlencode({
        "orgId": org, "schemaVersion": 1,
        "panes": json.dumps({"left": pane}, ensure_ascii=False, separators=(",", ":")),
    })


def project_explore(grafana, actor, project_id, service_id=None, *, traffic=None):
    zone_id = project_scope(grafana.zones, actor, project_id, service_id)
    zone = grafana.zone()
    if zone.id != zone_id:
        raise DomainError("not_found", "Grafana project source is not configured for this zone")
    org = stable_project_org(grafana, zone, project_id, traffic)
    project = "platform_project_id=" + json.dumps(project_id)
    metrics = ['__name__=~"http_server_request_duration_count|http_server_duration_milliseconds_count|probe_success"', project]
    # Alloy indexes these labels; Loki retains the same normalized fields as
    # structured metadata for OTLP. A pipeline filter covers both formats.
    logs = '{service_name=~".+"} | ' + project
    traces = 'resource.platform.project.id = ' + json.dumps(project_id)
    if service_id is not None:
        service = "platform_service_id=" + json.dumps(service_id)
        metrics.append(service)
        logs += ' | ' + service
        traces += ' && resource.platform.service.id = ' + json.dumps(service_id)
    return {"orgId": org, "explore": {
        "metrics": explore_url(grafana.url, org, {"type": "prometheus", "uid": "platform-prometheus"}, {"expr": "{" + ",".join(metrics) + "}"}),
        "logs": explore_url(grafana.url, org, {"type": "loki", "uid": "platform-loki"}, {"expr": logs}),
        "traces": explore_url(grafana.url, org, {"type": "tempo", "uid": "platform-tempo"}, {
            "queryType": "traceql", "query": "{ " + traces + " }", "limit": 20,
        }),
    }}


def vps_dashboard(grafana, host_metrics, actor, vps_id, *, traffic=None):
    zone_id = host_metrics.authorized_zone(actor, vps_id)
    actor.require("observability.zone.read")
    zone = grafana.zone()
    if zone.id != zone_id:
        raise DomainError("not_found", "VPS has no dashboard in public Grafana")
    ingress = primary_ingress_revision(grafana, zone, traffic)
    template = INFRASTRUCTURE_DASHBOARDS[0]
    accepted = (template, available_dashboard(template))
    for site in public_sites(zone, ingress):
        with site_client(grafana, zone, site, ingress) as client:
            board = grafana.request(client, "GET", "/api/dashboards/uid/platform-vps",
                                    headers={"X-Grafana-Org-Id": "1"}, allow_not_found=True)
        if not board or board.get("meta", {}).get("provisioned") is not True or {
            key: value for key, value in board.get("dashboard", {}).items() if key not in ("id", "version")
        } not in accepted:
            raise DomainError("conflict", "VPS-scoped Grafana dashboard has not been applied")
    verify_ingress(grafana, zone, traffic, ingress)
    return {"href": grafana.url + "/d/platform-vps/platform-vps?" + urlencode({"orgId": 1, "var-vps": vps_id})}
