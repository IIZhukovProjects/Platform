import pytest
from platform_backend.modules.observability.grafana import Grafana


@pytest.mark.parametrize("uid,org,provisioned", [
    ("platform-vps", 1, True),
    ("platform-application", 7, False),
])
@pytest.mark.parametrize("saved", [{}, {"homeDashboardId": 81}, {"homeDashboardUID": "team-dashboard"}])
def test_grafana_home_defaults_preserve_existing_choices(uid, org, provisioned, saved, monkeypatch):
    service = Grafana(None, None, "", "", "")
    calls = []

    def request(client, method, path, body=None, *, headers, **options):
        assert headers == {"X-Grafana-Org-Id": str(org)}
        calls.append((method, path, body))
        if path.startswith("/api/dashboards/uid/"):
            return {"meta": {"provisioned": provisioned, "folderUid": "operations"}}
        if (method, path) == ("GET", "/api/org/preferences"):
            return {"theme": "dark", **saved}

    monkeypatch.setattr(service, "request", request)
    service.sync_dashboards(None, org, [{"uid": uid}])
    writes = [item for item in calls if item[0] == "PATCH"]
    assert writes == ([] if saved else [("PATCH", "/api/org/preferences", {"homeDashboardUID": uid})])
    folders = [body.get("folderUid") for method, _, body in calls if method == "POST"]
    assert folders == ([] if provisioned else ["operations"])


def test_other_boards_do_not_change_home(monkeypatch):
    service = Grafana(None, None, "", "", "")
    def request(client, method, path, *args, **kwargs):
        assert path.startswith("/api/dashboards/")
    monkeypatch.setattr(service, "request", request)
    service.sync_dashboards(None, 4, [{"uid": "platform-project-logs"},
                                     {"uid": "platform-application", "tags": ["project", "vpn"]}])
