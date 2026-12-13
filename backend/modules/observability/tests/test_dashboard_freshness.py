from copy import deepcopy
from types import SimpleNamespace

import pytest

from platform_backend.modules.observability.dashboards import (
    AVAILABLE_PROMETHEUS,
    INFRASTRUCTURE_DASHBOARDS,
    PROMETHEUS,
    VPS_FILTER,
    available_dashboard,
    project_dashboards,
)


@pytest.mark.parametrize("name,slug,include_control_plane", [("Platform", "platform", True), ("Flowline", "flowline", False)])
def test_available_project_adds_only_scoped_http_age_stat(name, slug, include_control_plane):
    overview, logs, traces = project_dashboards(
        SimpleNamespace(name=name, slug=slug), include_control_plane=include_control_plane,
    )
    baseline = deepcopy(overview)
    result = available_dashboard(overview)
    assert overview == baseline
    assert result["uid"] == overview["uid"] == "platform-application"
    assert len(result["panels"]) == len(overview["panels"]) + 1
    assert [panel["id"] for panel in result["panels"][:-1]] == [panel["id"] for panel in overview["panels"]]
    alerts = overview["panels"][-1]
    assert alerts["datasource"] == PROMETHEUS
    assert alerts["targets"][0]["expr"] == 'ALERTS{alertstate="firing"}'
    assert result["panels"][-2] == alerts
    variables = [dict(variable, datasource=AVAILABLE_PROMETHEUS) for variable in overview["templating"]["list"]]
    assert result["templating"]["list"] == variables
    stat = result["panels"][-1]
    assert stat["type"] == "stat"
    assert stat["datasource"] == AVAILABLE_PROMETHEUS
    assert stat["fieldConfig"]["defaults"]["unit"] == "s"
    assert stat["targets"] == [{
        "refId": "A",
        "expr": 'time() - max(timestamp(http_server_request_duration_count{platform_application_id=~"$application",'
                'platform_environment_id=~"$environment",service_name=~"$service"}))',
        "instant": True,
        "range": False,
    }]
    assert available_dashboard(result) == result
    assert len(available_dashboard(logs)["panels"]) == len(logs["panels"])
    assert available_dashboard(traces) == traces


def test_regular_protected_project_keeps_original_panels():
    overview, logs, traces, runtime = project_dashboards(SimpleNamespace(name="VPN", slug="vpn"))
    assert [len(dashboard["panels"]) for dashboard in (overview, logs, traces, runtime)] == [12, 2, 1, 5]
    assert all(panel["datasource"] == PROMETHEUS for panel in overview["panels"])


@pytest.mark.parametrize("available", [False, True])
def test_vps_dashboard_uses_used_memory_and_reports_last_cpu_sample_per_host(available):
    vps, _, _, telemetry = INFRASTRUCTURE_DASHBOARDS
    result = available_dashboard(vps) if available else vps
    panels = {panel["id"]: panel for panel in result["panels"]}
    assert list(panels) == [1, 2, 3, 4, 5, 6, 7]
    assert panels[2]["targets"][0]["expr"] == 'max by (platform_vps_id) (system_memory_usage{state="used",' + VPS_FILTER + '})'
    assert panels[6]["datasource"] == PROMETHEUS
    assert panels[6]["targets"][0]["expr"] == 'ALERTS{alertstate="firing",' + VPS_FILTER + '}'
    assert panels[7]["type"] == "stat"
    assert panels[7]["datasource"] == (AVAILABLE_PROMETHEUS if available else PROMETHEUS)
    assert panels[7]["fieldConfig"]["defaults"]["unit"] == "s"
    assert panels[7]["targets"] == [{
        "refId": "A",
        "expr": 'time() - max by (platform_vps_id) (timestamp(system_cpu_load_average_1m{' + VPS_FILTER + '}))',
        "legendFormat": "{{platform_vps_id}}",
        "instant": True,
        "range": False,
    }]
    assert not any("process_resident_memory_bytes" in target["expr"]
                   for panel in panels.values() for target in panel["targets"])
    assert all(VPS_FILTER in target["expr"] for panel in panels.values() for target in panel["targets"])
    variable, = result["templating"]["list"]
    assert variable["name"] == "vps" and variable["allValue"] == ".*" and variable["includeAll"]
    assert variable["datasource"] == (AVAILABLE_PROMETHEUS if available else PROMETHEUS)
    assert telemetry["panels"][-1]["targets"][0]["expr"] == "sum by (job) (process_resident_memory_bytes)"
