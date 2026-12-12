from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

from platform_backend.modules.observability.dashboards import project_dashboards
from platform_backend.modules.observability.otlp_gateway import query_target


def test_project_default_trace_dashboard_queries_bounded_tenant_tempo_data():
    project = SimpleNamespace(name="Project", slug="ordinary-project")
    dashboards = {dashboard["uid"]: dashboard for dashboard in project_dashboards(project)}
    assert set(dashboards) == {"platform-application", "platform-project-logs", "platform-project-traces"}
    traces = dashboards["platform-project-traces"]
    assert traces["time"] == {"from": "now-15m", "to": "now"}
    assert traces["refresh"] == ""
    panel, = traces["panels"]
    target, = panel["targets"]
    assert panel["type"] == "table" and panel["datasource"] == {"type": "tempo", "uid": "platform-tempo"}
    assert target["queryType"] == "traceql" and target["tableType"] == "traces"
    assert target["limit"] == 20 and target["spss"] == 3
    params = {"q": target["query"], "limit": target["limit"], "spss": target["spss"]}
    service, port, path = query_target("/read/grafana/tempo/api/search?" + urlencode(params))
    assert (service, port, urlsplit(path).path) == ("tempo", 3200, "/api/search")
    assert parse_qs(urlsplit(path).query) == {"q": ["{}"], "limit": ["20"], "spss": ["3"]}
