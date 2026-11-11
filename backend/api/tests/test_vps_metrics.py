from platform_backend.modules.vps import state_repository as state_tables
import json
import time
from datetime import datetime, timezone
from sqlalchemy import insert
from platform_backend.api.tests.support import store, api
from platform_backend.modules.observability.models import MetricSeries


def test_vps_metrics_use_only_real_persisted_observations(api, store):
    start = int(time.time() // 60) * 60
    with store.engine.begin() as connection:
        for n, value in enumerate((0.2, 0.6)):
            connection.execute(
                insert(state_tables.observations).values(
                    id="metric-" + str(n),
                    host_id="vps_one",
                    received_at=start + 10 + n * 10,
                    payload=json.dumps(
                        {
                            "observedAt": 0,
                            "cpu": {"usageRatio": value},
                            "memory": {"usedBytes": 100 + n * 100},
                        }
                    ),
                )
            )
        connection.execute(
            insert(state_tables.observations).values(
                id="identity-only",
                host_id="vps_one",
                received_at=start + 25,
                payload='{"version":"0.2.0"}',
            )
        )
    query = {
        "fromAt": datetime.fromtimestamp(start, timezone.utc).isoformat(),
        "toAt": datetime.fromtimestamp(start + 60, timezone.utc).isoformat(),
        "stepSeconds": 60,
        "metrics": "cpu_usage_ratio,memory_used_bytes,disk_used_bytes",
    }
    response = api.get("/api/v1/vps/vps_one/metrics", params=query)
    assert response.status_code == 200, response.text
    values = {
        v["metric"]: MetricSeries.model_validate(v)
        for v in response.json()["entities"]["metricSeries"].values()
    }
    assert values["cpu_usage_ratio"].points[0][1] == 0.4
    assert values["memory_used_bytes"].points[0][1] == 150
    assert (
        values["disk_used_bytes"].points == []
        and values["disk_used_bytes"].availability == "unavailable"
    )
    assert values["cpu_usage_ratio"].points[0][0].timestamp() == start
    assert response.json()["meta"]["mock"] is False
    global_response = api.get(
        "/api/v1/metrics", params={**query, "targetType": "vps", "targetId": "vps_one"}
    )
    assert global_response.json()["entities"] == response.json()["entities"]


def test_metrics_validate_target_allowlist_bounds_and_auth(api):
    assert api.get("/api/v1/vps/missing/metrics").status_code == 404
    assert (
        api.get("/api/v1/vps/vps_one/metrics?metrics=arbitrary_promql").status_code
        == 422
    )
    assert api.get("/api/v1/vps/vps_one/metrics?stepSeconds=0").status_code == 422
    assert api.get("/api/v1/metrics?targetType=vps").status_code == 422
    assert (
        api.get(
            "/api/v1/metrics?targetType=vps&targetId=vps_one",
            headers={"Authorization": "wrong"},
        ).status_code
        == 401
    )
    response = api.get("/api/v1/metrics?targetType=application")
    assert response.status_code == 422
