"""PromQL for infrastructure resources, scoped by catalog identifiers."""

from datetime import UTC, datetime, timedelta
import hashlib
import json

from platform_backend.common.errors import DomainError
from .host_metrics import point
from .models import MetricSeries
from .otlp_gateway import INFRASTRUCTURE_SCOPE

DATA = {
    "database_up": ("max(platform_database_up{%s})", "bool"),
    "database_cpu": ("sum(rate(platform_database_cpu_seconds_total{%s}[5m]))", "cores"),
    "database_memory": ("sum(platform_database_memory_bytes{%s})", "bytes"),
}
ENGINE = {
    "postgresql": {
        "database_connections": ("sum(platform_postgresql_connections{%s})", "number"),
        "database_transactions": (
            "sum(rate(platform_postgresql_transactions_total{%s}[5m]))",
            "rate",
        ),
    },
    "kv": {
        "database_engine_memory": ("sum(platform_kv_memory_bytes{%s})", "bytes"),
        "database_operations": ("sum(platform_kv_operations_per_second{%s})", "rate"),
    },
}
INGRESS = {
    "ingress_rps": ("sum(rate(platform_ingress_requests_total{%s}[5m]))", "rate"),
    "ingress_connections": ("sum(platform_ingress_connections{%s})", "number"),
    "ingress_healthy_nodes": ("sum(platform_ingress_up{%s})", "number"),
}


def resource_series(queries, kind, identity, seconds, step, engine=None):
    repository = queries.zones.repository
    zone = next(
        (
            row
            for row in repository.list()
            if row.name == repository.store.config.grafana_zone_name
        ),
        None,
    )
    if zone is None:
        raise DomainError("not_found", "Зона инфраструктурных метрик не настроена")
    step = max(step, (seconds + 998) // 999)
    end = datetime.now(UTC).replace(microsecond=0)
    start = end - timedelta(seconds=seconds)
    label = (
        ("platform_cluster_id" if kind == "database" else "platform_pool_id")
        + "="
        + json.dumps(identity)
    )
    definitions = {**DATA, **ENGINE.get(engine, {})} if kind == "database" else INGRESS
    promql = " or ".join(
        f'label_replace(({expression % label}), "platform_metric", "{name}", "", ".*")'
        for name, (expression, _) in definitions.items()
    )
    response = queries.query_zone(
        zone.id,
        INFRASTRUCTURE_SCOPE,
        "metrics/range",
        {
            "query": promql,
            "start": int(start.timestamp()),
            "end": int(end.timestamp()),
            "step": step,
        },
    )
    if response.get("status") != "success":
        raise DomainError(
            "upstream_unavailable", "Не удалось получить метрики из Mimir"
        )
    points = {
        item["metric"].get("platform_metric"): [
            sample for value in item.get("values", []) if (sample := point(value))
        ]
        for item in response.get("data", {}).get("result", [])
    }
    result = []
    for name, (_, unit) in definitions.items():
        rows = points.get(name, [])
        result.append(
            MetricSeries(
                id="metric_"
                + hashlib.sha256(f"{kind}:{identity}:{name}".encode()).hexdigest()[:24],
                target={"type": kind, "id": identity},
                metric=name,
                unit=unit,
                aggregation="promql",
                fromAt=start,
                toAt=end,
                stepSeconds=step,
                points=rows,
                availability="available" if rows else "unavailable",
                missingReason=None if rows else "Нет измерений за выбранный период",
                observedAt=rows[-1][0] if rows else end,
            )
        )
    return result, step
