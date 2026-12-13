"""Grafana organizations and sources for projects assigned to the public zone."""

import httpx
from urllib.parse import quote

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.http import create_http_client
from platform_backend.modules.identity.grafana import CLIENT_ID, FLOW
from platform_backend.modules.identity.permissions import Principal
from .dashboards import INFRASTRUCTURE_DASHBOARDS, available_dashboard, project_dashboards
from .monitoring_repository import MonitoringRepository

SYSTEM = Principal("service:grafana", True)
DATASOURCES = "/api/v1/grafana/datasources"
INFRASTRUCTURE = "infrastructure"
INFRASTRUCTURE_ADMIN = "infrastructure-admin"


class Grafana:
    def __init__(self, zones, oauth, platform_url, grafana_url, zone_name, *,
                 metrics_sidecar_zones=frozenset(), available_metrics_scopes=frozenset()):
        self.zones = zones
        self.oauth = oauth
        self.platform_url = platform_url
        self.url = grafana_url
        self.zone_name = zone_name
        self.metrics_sidecar_zones = metrics_sidecar_zones
        self.available_metrics_scopes = available_metrics_scopes

    def zone(self):
        zone = next(
            (zone for zone in self.zones.repository.list() if zone.name == self.zone_name),
            None,
        )
        if zone is None:
            raise DomainError("unavailable", "Public Grafana zone is not configured")
        return zone

    def projects(self, zone):
        return self.zones.projects.all("projects", observability_zone_id=zone.id)

    def organizations(self, actor, zone):
        result = [
            project.id for project in self.projects(zone)
            if actor.allows("observability.read", [project.id])
        ]
        if actor.allows("observability.zone.manage"):
            result.append(INFRASTRUCTURE_ADMIN)
        elif actor.allows("observability.zone.read"):
            result.append(INFRASTRUCTURE)
        if not result:
            raise DomainError("forbidden", "No Grafana project access")
        return result

    def userinfo(self, actor, user):
        return {
            "sub": user["id"],
            "name": user["name"],
            "login": user["id"],
            # Use a stable identity owned by Platform, independent of editable email.
            "email": user["id"] + "@platform.invalid",
            "organizations": self.organizations(actor, self.zone()),
        }

    def sync(self, actor, *, dashboards=False):
        zone = self.zone()
        self.organizations(actor, zone)
        public = self.platform_url + FLOW
        successful = 0
        for name in ('primary', 'recovery') if zone.recovery else ('primary',):
            try:
                site = self.zones.grafana_credentials(SYSTEM, zone.id, name)
                with create_http_client(timeout=10, connect_timeout=3) as client:
                    client.base_url = httpx.URL(site["url"])
                    client.auth = (site["username"], site["password"])
                    self.sync_organizations(client, zone, public, dashboards=dashboards)
                successful += 1
            except (httpx.HTTPError, DomainError):
                # Both local SQLite Grafana databases need their own org/SSO
                # mappings. One unavailable site must not disable healthy SSO.
                continue
        if not successful:
            raise DomainError('upstream_unavailable', 'No Grafana site is available')

    def sync_organizations(self, client, zone, oauth_base, *, dashboards=False):
        orgs = {org["name"]: org["id"] for org in self.request(client, "GET", "/api/orgs")}
        projects = self.projects(zone)
        control_plane_project = None
        if projects and (dashboards or any("Platform " + project.id not in orgs for project in projects)):
            config = MonitoringRepository(self.zones.repository.store).get(zone.id)
            if config and config.zoneId == zone.id:
                control_plane_project = config.platformProjectId

        mapping = [INFRASTRUCTURE_ADMIN + ":1:Admin", INFRASTRUCTURE + ":1:Viewer"]
        available = dashboards and zone.id in self.metrics_sidecar_zones

        def sync_sources(org, scope):
            if available and scope in self.available_metrics_scopes:
                self.sync_sources(client, org, scope, available=True)
            else:
                self.sync_sources(client, org, scope)

        def dashboard_mode(scope, boards):
            return tuple(map(available_dashboard, boards)) if available and scope in self.available_metrics_scopes else boards

        sync_sources(1, INFRASTRUCTURE)
        if dashboards:
            self.sync_dashboards(client, 1, dashboard_mode(INFRASTRUCTURE, INFRASTRUCTURE_DASHBOARDS))
        for project in projects:
            org_name = "Platform " + project.id
            org_id = orgs.get(org_name)
            new_org = org_id is None
            if new_org:
                created = self.request(client, "POST", "/api/orgs", {"name": org_name}, allow_conflict=True)
                org_id = (
                    created["orgId"] if created else
                    self.request(client, "GET", "/api/orgs/name/" + quote(org_name, safe=""))["id"]
                )
            sync_sources(org_id, project.id)
            if new_org or dashboards:
                self.sync_dashboards(client, org_id, dashboard_mode(project.id, project_dashboards(
                    project, include_control_plane=project.id == control_plane_project,
                )))
            mapping.append(f"{project.id}:{org_id}:Viewer")
        settings = {
            "name": "Platform",
            "enabled": True,
            "autoLogin": True,
            "allowSignUp": True,
            "clientId": CLIENT_ID,
            "clientSecret": self.oauth.client_secret,
            "authUrl": oauth_base + "/authorize",
            "tokenUrl": oauth_base + "/token",
            "apiUrl": oauth_base + "/userinfo",
            "loginAttributePath": "login",
            "orgAttributePath": "organizations",
            "orgMapping": " ".join(mapping),
            "roleAttributeStrict": True,
            "usePkce": True,
            "scopes": "profile email",
        }
        path = "/api/v1/sso-settings/generic_oauth"
        current = self.request(client, "GET", path).get("settings", {})
        if any(current.get(key) != value for key, value in settings.items() if key != "clientSecret"):
            self.request(client, "PUT", path, {"settings": settings})

    def sync_dashboards(self, client, org, dashboards):
        headers = {"X-Grafana-Org-Id": str(org)}
        for dashboard in dashboards:
            existing = self.request(client, "GET", "/api/dashboards/uid/" + quote(dashboard["uid"], safe=""),
                                    headers=headers, allow_not_found=True)
            if existing and existing.get("meta", {}).get("provisioned"):
                # File provisioning remains the sole owner of these dashboards.
                # Their content is updated with the installation bundle.
                continue
            self.request(client, "POST", "/api/dashboards/db", {
                "dashboard": dashboard, "overwrite": True,
            }, headers=headers)

    def sync_sources(self, client, org, scope, *, available=False):
        headers = {"X-Grafana-Org-Id": str(org)}
        existing = {
            row["uid"]: row
            for row in self.request(client, "GET", "/api/datasources", headers=headers)
        }
        sources = [("prometheus", "Metrics"), ("loki", "Logs"), ("tempo", "Traces")]
        if available:
            sources.append(("prometheus-available", "Available metrics"))
        for signal, title in sources:
            uid = "platform-" + signal
            source = {
                "uid": uid, "name": title, "type": signal.removesuffix("-available"), "access": "proxy",
                "url": self.platform_url + DATASOURCES + "/" + scope + "/" + signal,
                "isDefault": signal == "prometheus",
                "jsonData": {"oauthPassThru": True},
                "basicAuth": False,
            }
            if signal == "loki":
                source["jsonData"]["derivedFields"] = [{
                    "name": "TraceID", "matcherRegex": r'(?:trace_id|traceId)["\s:=]+([0-9a-f]{32})',
                    "datasourceUid": "platform-tempo", "url": "${__value.raw}",
                }]
            elif signal == "tempo":
                source["jsonData"]["tracesToLogsV2"] = {
                    "datasourceUid": "platform-loki", "spanStartTimeShift": "-1m", "spanEndTimeShift": "1m",
                    "filterByTraceID": False, "filterBySpanID": False, "customQuery": True,
                    "query": '{service_name=~".+"} | trace_id="${__span.traceId}"', "tags": [{"key": "service.name", "value": "service_name"}],
                }
            path = "/api/datasources"
            old = existing.get(uid)
            if old is None:
                self.request(client, "POST", path, source, headers=headers, allow_conflict=True)
            elif old["url"] != source["url"] or any(old.get("jsonData", {}).get(key) != value for key, value in source["jsonData"].items()):
                self.request(client, "PUT", path + "/uid/" + uid, source, headers=headers)

    @staticmethod
    def request(client, method, path, body=None, *, headers=None, allow_conflict=False, allow_not_found=False):
        try:
            response = client.request(method, path, json=body, headers=headers)
            if (allow_conflict and response.status_code == 409) or (allow_not_found and response.status_code == 404):
                return None
            response.raise_for_status()
            return response.json() if response.content else None
        except (httpx.HTTPError, ValueError) as exc:
            raise DomainError("upstream_unavailable", "The Grafana API request failed") from exc
