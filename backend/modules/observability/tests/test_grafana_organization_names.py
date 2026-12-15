from copy import deepcopy
import json
from types import SimpleNamespace

import httpx
import pytest

from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.grafana import CLIENT_ID
from platform_backend.modules.observability.grafana import DATASOURCES, SSO_SETTINGS, Grafana
from platform_backend.modules.observability.monitoring_repository import MonitoringRepository


PLATFORM = "https://platform.example"
OAUTH = PLATFORM + "/api/v1/grafana/oauth"
ZONE = SimpleNamespace(id="obs_zone", name="Public")


def project(identifier, name, slug):
    return SimpleNamespace(id=identifier, name=name, slug=slug)


def project_sources(scope):
    return [{"uid": "platform-" + signal, "type": signal,
             "url": PLATFORM + DATASOURCES + f"/{scope}/{signal}",
             "jsonData": {"oauthPassThru": True}} for signal in ("prometheus", "loki", "tempo")]


class GrafanaAPI:
    def __init__(self, names, mapping=None, sources=None):
        self.names = {1: "Main Org.", **names}
        self.settings = {} if mapping is None else {
            "clientId": CLIENT_ID, "apiUrl": OAUTH + "/userinfo", "orgAttributePath": "organizations",
            "orgMapping": mapping,
        }
        self.sources = sources or {}
        self.writes = []
        self.source_reads = []
        self.fail_rename = False
        self.fail_rename_target = None
        self.provisioned_sources = {}

    def request(self, request):
        method, path = request.method, request.url.path
        if method != "GET":
            self.writes.append((method, path))
        if path == SSO_SETTINGS:
            if method == "PUT":
                self.settings = json.loads(request.content)["settings"]
            return httpx.Response(200, json={"settings": self.settings})
        if path == "/api/orgs" and method == "GET":
            return httpx.Response(200, json=[{"id": org, "name": name} for org, name in self.names.items()])
        if path == "/api/orgs" and method == "POST":
            name = json.loads(request.content)["name"]
            assert name not in self.names.values()
            ident = max(self.names) + 1
            self.names[ident] = name
            return httpx.Response(200, json={"orgId": ident})
        if path.startswith("/api/orgs/") and method == "PUT":
            org = int(path.rsplit("/", 1)[1])
            assert org in self.names
            name = json.loads(request.content)["name"]
            if self.fail_rename or name == self.fail_rename_target:
                return httpx.Response(503)
            assert all(other.casefold() != name.casefold() for key, other in self.names.items() if key != org)
            self.names[org] = name
            return httpx.Response(200, json={"message": "Organization updated"})
        if path == "/api/datasources" and method == "GET":
            org = int(request.headers["X-Grafana-Org-Id"])
            self.source_reads.append(org)
            return httpx.Response(200, json=self.sources.get(org, []))
        raise AssertionError((method, path))


@pytest.fixture
def sync(monkeypatch):
    def run(api, projects, *, dashboards=False):
        grafana = Grafana(SimpleNamespace(repository=SimpleNamespace(store=None)),
                          SimpleNamespace(client_secret="synthetic-test"), PLATFORM, "https://grafana.example", ZONE.name)
        data, boards = [], []
        monkeypatch.setattr(MonitoringRepository, "get", lambda *_: None)
        monkeypatch.setattr(grafana, "projects", lambda _: projects)

        def sync_sources(_, org, scope, *, existing):
            data.append((org, scope))
            if org != 1:
                assert existing == api.sources.get(org, [])
                api.sources[org] = api.provisioned_sources.get(org, project_sources(scope))

        monkeypatch.setattr(grafana, "sync_sources", sync_sources)
        monkeypatch.setattr(grafana, "sync_dashboards", lambda _, org, _boards: boards.append(org))
        with httpx.Client(base_url="https://grafana.example", transport=httpx.MockTransport(api.request)) as client:
            grafana.sync_organizations(client, ZONE, OAUTH, dashboards=dashboards)
        return data, boards
    return run


def test_login_preserves_legacy_name_until_explicit_dashboard_configure(sync):
    item = project("prj_alpha", "Красивое имя", "alpha")
    api = GrafanaAPI({2: "Platform prj_alpha"})
    assert sync(api, [item]) == ([(1, "infrastructure"), (2, item.id)], [])
    assert api.names[2] == "Platform prj_alpha"
    assert "prj_alpha:2:Viewer" in api.settings["orgMapping"].split()
    assert api.writes == [("PUT", SSO_SETTINGS)]

    api.writes.clear()
    api.source_reads.clear()
    assert sync(api, [item], dashboards=True)[1] == [1, 2]
    assert api.names[2] == item.name and api.writes == [("PUT", "/api/orgs/2")]
    assert api.source_reads == [2, 2]

    api.writes.clear()
    api.source_reads.clear()
    item.name, item.slug = "Новое имя", "renamed"
    sync(api, [item])
    assert api.names[2] == "Новое имя" and api.writes == [("PUT", "/api/orgs/2")]
    assert api.source_reads == [2, 2]
    api.writes.clear()
    api.source_reads.clear()
    sync(api, [item])
    assert api.writes == [] and api.source_reads == [2]


def test_legacy_slug_requires_scoped_sources_and_collision_keeps_foreign_org(sync):
    item = project("prj_alpha", "Human", "alpha")
    sources = project_sources("prj_alpha")
    misplaced = deepcopy(sources)
    misplaced[1]["url"] = misplaced[1]["url"].replace("prj_alpha", "prj_other")
    api = GrafanaAPI({2: "Platform old-slug", 3: "Human", 4: "alpha"}, sources={2: sources, 3: misplaced})
    assert sync(api, [item])[1] == []
    assert api.names == {1: "Main Org.", 2: "Human (alpha)", 3: "Human", 4: "alpha"}
    assert "prj_alpha:2:Viewer" in api.settings["orgMapping"].split()


def test_new_project_is_created_once_and_gets_a_clean_display_name(sync):
    item = project("prj_new", "New project", "new-project")
    api = GrafanaAPI({})
    assert sync(api, [item])[1] == [2]
    assert api.names[2] == "New project"
    assert api.writes == [("POST", "/api/orgs"), ("PUT", SSO_SETTINGS), ("PUT", "/api/orgs/2")]
    api.writes.clear()
    assert sync(api, [item])[1] == []
    assert api.writes == []


def test_duplicate_display_names_keep_separate_org_ids(sync):
    items = [project("prj_a", "Shared", "alpha"), project("prj_b", "SHARED", "beta")]
    api = GrafanaAPI({2: "Platform prj_a", 3: "Platform prj_b"})
    sync(api, items, dashboards=True)
    assert api.names[2] == "Shared (alpha)" and api.names[3] == "SHARED (beta)"
    assert {"prj_a:2:Viewer", "prj_b:3:Viewer"} <= set(api.settings["orgMapping"].split())
    api.writes.clear()
    sync(api, items)
    assert api.writes == []


def test_name_swap_keeps_both_numeric_org_ids(sync):
    items = [project("prj_a", "Second", "alpha"), project("prj_b", "First", "beta")]
    api = GrafanaAPI({2: "First", 3: "Second"}, "prj_a:2:Viewer prj_b:3:Viewer",
                     {2: project_sources("prj_a"), 3: project_sources("prj_b")})
    sync(api, items)
    assert api.names == {1: "Main Org.", 2: "Second", 3: "First"}
    assert [path for _, path in api.writes if path.startswith("/api/orgs/")] == [
        "/api/orgs/2", "/api/orgs/3", "/api/orgs/2",
    ]


def test_login_finishes_interrupted_name_swap_without_reclassifying_temporary_name_as_legacy(sync):
    items = [project("prj_a", "Second", "alpha"), project("prj_b", "First", "beta")]
    api = GrafanaAPI({2: "First", 3: "Second"}, "prj_a:2:Viewer prj_b:3:Viewer",
                     {2: project_sources("prj_a"), 3: project_sources("prj_b")})
    api.fail_rename_target = "First"
    with pytest.raises(DomainError, match="Grafana API request failed"):
        sync(api, items)
    assert api.names[2] != "Platform prj_a"
    assert api.names[3] == "Second"
    api.fail_rename_target = None
    sync(api, items)
    assert api.names[2] == "Second" and api.names[3] == "First"


def test_vpn_org_name_and_settings_are_preserved_with_existing_mapping(sync):
    item = project("prj_vpn", "New VPN name", "vpn")
    api = GrafanaAPI({2: "Existing VPN name"}, "prj_vpn:2:Viewer", {2: project_sources("prj_vpn")})
    assert sync(api, [item]) == ([(1, "infrastructure"), (2, "prj_vpn")], [])
    assert api.names[2] == "Existing VPN name"
    assert "prj_vpn:2:Viewer" in api.settings["orgMapping"].split()
    assert api.writes == [("PUT", SSO_SETTINGS)]


@pytest.mark.parametrize("existing", [False, True])
def test_vpn_retains_legacy_provisioning_without_sso_settings(sync, existing):
    item = project("prj_vpn", "Display name", "vpn")
    api = GrafanaAPI({2: "Platform prj_vpn"} if existing else {})
    assert sync(api, [item])[1] == ([] if existing else [2])
    assert api.names[2] == "Platform prj_vpn"
    assert "prj_vpn:2:Viewer" in api.settings["orgMapping"].split()
    assert all(not path.startswith("/api/orgs/") for _, path in api.writes)


def test_dashboard_configure_does_not_rename_vpn(sync):
    item = project("prj_vpn", "New VPN name", "vpn")
    api = GrafanaAPI({2: "Platform prj_vpn"})
    assert sync(api, [item], dashboards=True)[1] == [1, 2]
    assert api.names[2] == "Platform prj_vpn" and api.source_reads == [2]


def test_conflicting_org_mapping_fails_before_any_write(sync):
    item = project("prj_alpha", "Alpha", "alpha")
    api = GrafanaAPI({2: "Platform prj_alpha"}, "prj_alpha:2:Viewer prj_other:2:Viewer")
    with pytest.raises(DomainError, match="Conflicting Grafana project organization"):
        sync(api, [item])
    assert api.writes == []


def test_legacy_and_known_org_must_agree_before_writes(sync):
    item = project("prj_alpha", "Alpha", "alpha")
    api = GrafanaAPI({2: "Platform prj_alpha", 3: "Alpha"}, "prj_alpha:3:Viewer",
                     {3: project_sources("prj_alpha")})
    with pytest.raises(DomainError, match="Legacy and mapped Grafana organizations disagree"):
        sync(api, [item])
    assert api.writes == []


@pytest.mark.parametrize("observed", [[], project_sources("prj_other"), project_sources("prj_alpha")[:1]])
def test_nonlegacy_mapped_org_requires_exact_scoped_sources(sync, observed):
    item = project("prj_alpha", "Alpha", "alpha")
    api = GrafanaAPI({2: "Alpha"}, "prj_alpha:2:Viewer", {2: observed})
    with pytest.raises(DomainError, match="organization sources do not match its project"):
        sync(api, [item])
    assert api.writes == [] and api.source_reads == [2]


def test_retry_after_rename_failure_uses_already_published_mapping(sync):
    item = project("prj_alpha", "Alpha", "alpha")
    api = GrafanaAPI({})
    api.fail_rename = True
    with pytest.raises(DomainError, match="Grafana API request failed"):
        sync(api, [item])
    assert api.names[2] == "Platform prj_alpha"
    assert "prj_alpha:2:Viewer" in api.settings["orgMapping"].split()

    api.fail_rename = False
    api.writes.clear()
    assert sync(api, [item])[1] == [] and api.names[2] == "Platform prj_alpha"
    assert api.writes == []
    assert sync(api, [item], dashboards=True)[1] == [1, 2]
    assert api.names[2] == "Alpha" and api.writes == [("PUT", "/api/orgs/2")]


@pytest.mark.parametrize("invalid", ["missing", "type", "scope", "oauth"])
def test_rename_checks_sources_persisted_after_provisioning(sync, invalid):
    item = project("prj_new", "New display name", "new-project")
    api = GrafanaAPI({})
    persisted = project_sources(item.id)
    if invalid == "missing":
        persisted.pop()
    elif invalid == "type":
        persisted[1]["type"] = "prometheus"
    elif invalid == "scope":
        persisted[1]["url"] = persisted[1]["url"].replace(item.id, "prj_other")
    else:
        persisted[1]["jsonData"]["oauthPassThru"] = False
    api.provisioned_sources[2] = persisted

    with pytest.raises(DomainError, match="organization sources are not ready for rename"):
        sync(api, [item])
    assert api.names[2] == "Platform prj_new"
    assert api.source_reads == [2, 2]
    assert ("PUT", "/api/orgs/2") not in api.writes


def test_platform_admin_roles_and_demotion(monkeypatch):
    from platform_backend.modules.identity.permissions import Principal
    grafana = Grafana(None, None, PLATFORM, "https://grafana.example", ZONE.name)
    projects = [project("prj_alpha", "Alpha", "alpha"), project("prj_vpn", "VPN", "vpn")]
    monkeypatch.setattr(grafana, "projects", lambda _: projects)
    assert grafana.organizations(Principal("user", True), ZONE) == [
        "platform-admin-prj_alpha", "prj_vpn", "infrastructure-admin"
    ]
    grants = (("project", "prj_alpha", ("observability.read",)),
              ("platform", None, ("observability.zone.manage",)))
    assert grafana.organizations(Principal("user", False, grants), ZONE) == [
        "prj_alpha", "infrastructure-admin"
    ]


def test_new_and_existing_projects_keep_paired_roles(sync):
    items = [project("prj_alpha", "Alpha", "alpha"), project("prj_beta", "Beta", "beta")]
    api = GrafanaAPI({2: "Alpha"}, "prj_alpha:2:Viewer", {2: project_sources("prj_alpha")})
    sync(api, items)
    first = api.settings["orgMapping"]
    for item, org in zip(items, [2, 3]):
        assert f"{item.id}:{org}:Viewer" in first.split()
        assert f"platform-admin-{item.id}:{org}:Admin" in first.split()
    sync(api, items)
    assert api.settings["orgMapping"] == first


def test_admin_alias_cannot_cross_projects(sync):
    api = GrafanaAPI({2: "Alpha", 3: "Beta"}, "prj_alpha:2:Viewer platform-admin-prj_alpha:3:Admin")
    with pytest.raises(DomainError):
        sync(api, [project("prj_alpha", "Alpha", "alpha")])
    assert not api.writes
