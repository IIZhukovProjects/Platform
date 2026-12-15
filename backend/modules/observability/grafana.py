"""Grafana organizations and sources for projects assigned to the public zone."""

from collections import Counter, defaultdict
from unicodedata import normalize
from urllib.parse import quote

import httpx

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
SSO_SETTINGS = "/api/v1/sso-settings/generic_oauth"
PROJECT_SOURCES = (("prometheus", "Metrics"), ("loki", "Logs"), ("tempo", "Traces"))
ORGANIZATION_NAME_LIMIT = 190


def admin_scope(project_id):
    return "platform-admin-" + project_id


def organization_key(name):
    return normalize("NFKC", name).strip().casefold()


def legacy_organization_name(project):
    return "Platform " + project.id


def organization_names(projects, ids, orgs):
    preferred = {project.id: project.name.strip() or project.slug.strip() or project.id for project in projects}
    slugs = {project.id: project.slug.strip()[:48] or project.id[-40:] for project in projects}
    counts = Counter(map(organization_key, preferred.values()))
    managed_ids = set(ids.values())
    taken = {organization_key(name) for org, name in orgs.items() if org not in managed_ids}
    taken.update(organization_key(legacy_organization_name(project)) for project in projects)
    result = {}
    for project, name in preferred.items():
        key = organization_key(name)
        if counts[key] == 1 and key not in taken and len(name) <= ORGANIZATION_NAME_LIMIT:
            result[project] = name
            taken.add(key)
    for project, name in sorted(preferred.items()):
        if project in result:
            continue
        index = 1
        while True:
            suffix = f" ({slugs[project]})" if index == 1 else f" ({slugs[project]}, {index})"
            candidate = name[:ORGANIZATION_NAME_LIMIT - len(suffix)].rstrip() + suffix
            key = organization_key(candidate)
            if key not in taken:
                result[project] = candidate
                taken.add(key)
                break
            index += 1
    return result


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
            admin_scope(project.id) if actor.admin and project.slug.casefold() != "vpn" else project.id
            for project in self.projects(zone)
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
        current = self.request(client, "GET", SSO_SETTINGS).get("settings", {})
        orgs = {org["id"]: org["name"] for org in self.request(client, "GET", "/api/orgs")}
        projects = self.projects(zone)
        protected = {project.id for project in projects if project.slug.casefold() == "vpn"}
        org_ids, new_orgs, preserved_mapping, existing_sources = self.project_organizations(
            client, projects, orgs, current, oauth_base,
        )
        control_plane_project = None
        if projects and (dashboards or new_orgs):
            config = MonitoringRepository(self.zones.repository.store).get(zone.id)
            if config and config.zoneId == zone.id:
                control_plane_project = config.platformProjectId

        mapping = [INFRASTRUCTURE_ADMIN + ":1:Admin", INFRASTRUCTURE + ":1:Viewer"]
        available = dashboards and zone.id in self.metrics_sidecar_zones

        def sync_sources(org, scope):
            if available and scope in self.available_metrics_scopes:
                self.sync_sources(client, org, scope, available=True, existing=existing_sources.get(org))
            else:
                self.sync_sources(client, org, scope, existing=existing_sources.get(org))

        def dashboard_mode(scope, boards):
            return tuple(map(available_dashboard, boards)) if available and scope in self.available_metrics_scopes else boards

        sync_sources(1, INFRASTRUCTURE)
        if dashboards:
            self.sync_dashboards(client, 1, dashboard_mode(INFRASTRUCTURE, INFRASTRUCTURE_DASHBOARDS))
        for project in projects:
            org_id = org_ids[project.id]
            sync_sources(org_id, project.id)
            if project.id in new_orgs or dashboards:
                self.sync_dashboards(client, org_id, dashboard_mode(project.id, project_dashboards(
                    project, include_control_plane=project.id == control_plane_project,
                )))
            preserved = preserved_mapping.get(project.id) if project.id in protected else None
            mapping.extend(preserved or [f"{project.id}:{org_id}:Viewer"])
            if project.id not in protected:
                mapping.append(f"{admin_scope(project.id)}:{org_id}:Admin")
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
        if any(current.get(key) != value for key, value in settings.items() if key != "clientSecret"):
            self.request(client, "PUT", SSO_SETTINGS, {"settings": settings})
        renameable = [
            project for project in projects
            if project.id not in protected and (
                dashboards or project.id in new_orgs
                or orgs[org_ids[project.id]] != legacy_organization_name(project)
            )
        ]
        self.rename_organizations(client, renameable, {p.id: org_ids[p.id] for p in renameable}, orgs)

    def project_organizations(self, client, projects, orgs, current, oauth_base):
        entries = []
        if (current.get("clientId") == CLIENT_ID and current.get("apiUrl") == oauth_base + "/userinfo"
                and current.get("orgAttributePath") == "organizations"):
            entries = (current.get("orgMapping") or "").split()
        by_scope, owners = defaultdict(set), defaultdict(set)
        mapping_entries = defaultdict(list)
        aliases = {admin_scope(p.id): p.id for p in projects}
        for entry in entries:
            parts = entry.split(":")
            if len(parts) != 3:
                continue
            scope, org, role = parts
            if org.isascii() and org.isdecimal() and len(org) <= 19 and int(org) in orgs:
                # The admin alias must be paired with the same project's Viewer mapping.
                if scope in aliases and role == "Admin":
                    if f"{aliases[scope]}:{org}:Viewer" not in entries:
                        raise DomainError("upstream_unavailable", "Unpaired Grafana administrator mapping")
                    owners[int(org)].add(aliases[scope])
                    continue
                owners[int(org)].add(scope)
                if role in {"Viewer", "Editor", "Admin"}:
                    by_scope[scope].add(int(org))
                    mapping_entries[scope].append(entry)

        canonical = {legacy_organization_name(project): project.id for project in projects}
        names = {name: org for org, name in orgs.items()}
        ids = {}
        sources = {}

        def read_sources(org):
            if org not in sources:
                sources[org] = self.request(client, "GET", "/api/datasources", headers={"X-Grafana-Org-Id": str(org)})
            return sources[org]

        def bind(scope, org, *, verify=False):
            if (type(org) is not int or org <= 1 or org in ids.values()
                    or owners[org] - {scope} or canonical.get(orgs[org], scope) != scope):
                raise DomainError("upstream_unavailable", "Conflicting Grafana project organization")
            observed, confirmed = self.organization_source_scopes(read_sources(org))
            if observed - {scope} or (verify and confirmed != scope):
                raise DomainError("upstream_unavailable", "Grafana organization sources do not match its project")
            ids[scope] = org

        for project in projects:
            known = by_scope[project.id]
            legacy = names.get(legacy_organization_name(project))
            if len(known) > 1:
                raise DomainError("upstream_unavailable", "Multiple Grafana organizations for one project")
            if known:
                org = next(iter(known))
                if legacy is not None and legacy != org:
                    raise DomainError("upstream_unavailable", "Legacy and mapped Grafana organizations disagree")
                bind(project.id, org, verify=legacy is None)
            elif legacy is not None:
                bind(project.id, legacy)

        missing = {project.id for project in projects if project.id not in ids}
        if missing:
            # A legacy slug or display name alone cannot identify the tenant.
            # Discover existing Platform-owned sources before creating an org.
            for org, name in orgs.items():
                if org <= 1 or org in ids.values() or owners[org] or name in canonical:
                    continue
                _, source_scope = self.organization_source_scopes(read_sources(org))
                if source_scope in missing:
                    if source_scope in ids:
                        raise DomainError("upstream_unavailable", "Multiple legacy Grafana organizations for one project")
                    bind(source_scope, org)

        new_orgs = set()
        for project in projects:
            if project.id in ids:
                continue
            name = legacy_organization_name(project)
            created = self.request(client, "POST", "/api/orgs", {"name": name}, allow_conflict=True)
            org = (created["orgId"] if created else
                   self.request(client, "GET", "/api/orgs/name/" + quote(name, safe=""))["id"])
            if org in orgs and orgs[org] != name:
                raise DomainError("upstream_unavailable", "Grafana organization identity changed")
            orgs[org] = name
            bind(project.id, org)
            new_orgs.add(project.id)
        return ids, new_orgs, mapping_entries, sources

    def organization_source_scopes(self, sources):
        by_uid = {source["uid"]: source for source in sources}
        observed, verified = set(), {}
        prefix = self.platform_url + DATASOURCES + "/"
        for signal, _ in PROJECT_SOURCES:
            source = by_uid.get("platform-" + signal, {})
            url = source.get("url")
            if isinstance(url, str) and url.startswith(prefix) and url.endswith("/" + signal):
                scope = url[len(prefix):-len(signal) - 1]
                observed.add(scope)
                if source.get("type") == signal and (source.get("jsonData") or {}).get("oauthPassThru") is True:
                    verified[signal] = scope
        confirmed = next(iter(observed)) if len(observed) == 1 and len(verified) == len(PROJECT_SOURCES) else None
        return observed, confirmed

    def rename_organizations(self, client, projects, ids, orgs):
        targets = {ids[scope]: name for scope, name in organization_names(projects, ids, orgs).items()}
        pending = {org: name for org, name in targets.items() if orgs[org] != name}
        scopes = {org: scope for scope, org in ids.items()}

        def rename(org, name):
            # Confirm persisted sources. A create conflict or an incomplete
            # update may leave Grafana in a different state than requested.
            sources = self.request(client, "GET", "/api/datasources", headers={"X-Grafana-Org-Id": str(org)})
            _, confirmed = self.organization_source_scopes(sources)
            if confirmed != scopes[org]:
                raise DomainError("upstream_unavailable", "Grafana organization sources are not ready for rename")
            self.request(client, "PUT", f"/api/orgs/{org}", {"name": name})
            orgs[org] = name

        while pending:
            occupied = defaultdict(set)
            for org, name in orgs.items():
                occupied[organization_key(name)].add(org)
            movable = [org for org, name in pending.items() if occupied[organization_key(name)] <= {org}]
            if movable:
                for org in movable:
                    rename(org, pending.pop(org))
                continue
            # Free one name when renames form a cycle. The numeric SSO mapping
            # is already durable. Use a distinct temporary name so ordinary
            # login can retry a partial swap without renaming legacy orgs.
            org = min(pending)
            name = f"Platform rename {org}"
            reserved = occupied.keys() | {organization_key(label) for label in targets.values()}
            while organization_key(name) in reserved:
                name += "-"
            rename(org, name)

    def sync_dashboards(self, client, org, dashboards):
        headers = {"X-Grafana-Org-Id": str(org)}
        home = None
        for dashboard in dashboards:
            uid = dashboard["uid"]
            if uid in {"platform-vps", "platform-application"} and "vpn" not in dashboard.get("tags", []):
                home = uid
            existing = self.request(client, "GET", "/api/dashboards/uid/" + quote(uid, safe=""),
                                    headers=headers, allow_not_found=True)
            meta = existing.get("meta", {}) if existing else {}
            if meta.get("provisioned"):
                # File provisioning remains the sole owner of these dashboards.
                # Their content is updated with the installation bundle.
                continue
            payload = {"dashboard": dashboard, "overwrite": True}
            if meta.get("folderUid"):
                payload["folderUid"] = meta["folderUid"]
            self.request(client, "POST", "/api/dashboards/db", payload, headers=headers)
        if home:
            preferences = self.request(client, "GET", "/api/org/preferences", headers=headers)
            if not (preferences.get("homeDashboardUID") or preferences.get("homeDashboardId")):
                # Org defaults must preserve personal home dashboards and other preferences.
                self.request(client, "PATCH", "/api/org/preferences", {"homeDashboardUID": home}, headers=headers)

    def sync_sources(self, client, org, scope, *, available=False, existing=None):
        headers = {"X-Grafana-Org-Id": str(org)}
        if existing is None:
            existing = self.request(client, "GET", "/api/datasources", headers=headers)
        existing = {row["uid"]: row for row in existing}
        sources = PROJECT_SOURCES
        if available:
            sources += (("prometheus-available", "Available metrics"),)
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
