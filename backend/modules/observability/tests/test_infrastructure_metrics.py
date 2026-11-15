from platform_backend.modules.observability.dashboards import (
    INFRASTRUCTURE_DASHBOARDS,
    PROJECT_DASHBOARD,
)
from platform_backend.modules.observability.infrastructure_metrics import metric_request


def test_metrics_are_numeric_and_counters_stay_cumulative():
    request = metric_request(
        {"platform_pool_id": "edge_proof"},
        {"platform_ingress_up": 1, "invalid": None},
        {"platform_ingress_requests_total": 42},
    )
    gauge, counter = request.resource_metrics[0].scope_metrics[0].metrics
    assert gauge.gauge.data_points[0].as_double == 1
    assert counter.sum.is_monotonic and counter.sum.aggregation_temporality == 2
    assert counter.sum.data_points[0].attributes[0].value.string_value == "edge_proof"


def test_dashboards_use_scoped_datasources():
    assert len({board["uid"] for board in INFRASTRUCTURE_DASHBOARDS}) == 4
    for board in (*INFRASTRUCTURE_DASHBOARDS, PROJECT_DASHBOARD):
        for panel in board["panels"]:
            assert panel["datasource"]["uid"] in (
                "platform-prometheus",
                "platform-loki",
            )
            assert panel["targets"][0]["expr"]
    assert (
        "rate(platform_ingress_requests_total"
        in INFRASTRUCTURE_DASHBOARDS[2]["panels"][0]["targets"][0]["expr"]
    )
