"""Fixed PromQL for an authorized VPS in its assigned infrastructure tenant."""

import hashlib
import json
import math
from datetime import UTC, datetime, timedelta

from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.repository import host_project_ids

from .models import MetricSeries
from .otlp_gateway import INFRASTRUCTURE_SCOPE
from .repository import CollectorRepository, MonitoringRepository


def expressions(host_id):
    match = "platform_vps_id=" + json.dumps(host_id)
    cpu = f'system_cpu_time{{{match},state="idle"}}'
    ram = f'system_memory_usage{{{match},state!="free"}}'
    disk = f'system_filesystem_usage{{{match},mountpoint="/",state="used"}}'
    return {
        "cpu_usage_ratio": (f"clamp(1 - avg(rate({cpu}[2m])), 0, 1)", "ratio"),
        "memory_used_bytes": (f"sum({ram})", "bytes"),
        "disk_used_bytes": (f"max({disk})", "bytes"),
    }


def point(value):
    try:
        stamp, number = map(float, value)
        if math.isfinite(stamp) and math.isfinite(number):
            return datetime.fromtimestamp(stamp, UTC), number
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


class HostMetrics:
    def __init__(self, queries):
        self.queries = queries
        self.zones = queries.zones.repository
        self.store = self.zones.store
        self.collectors = CollectorRepository(self.store)

    def read(self, actor, host_id, seconds, step, latest=False):
        host = self.store.host(host_id)
        if host is None:
            raise DomainError("not_found", "VPS not found")
        projects = host_project_ids(self.store, host_id)
        actor.require("vps.read", projects)
        actor.require("vps.metrics.read", projects)
        collector = self.collectors.get(host_id)
        zone_id = (
            collector["zone_id"]
            if collector and collector["enabled"]
            else next(
                (
                    zone.id
                    for zone in self.zones.list()
                    if zone.primary.vpsId == host_id
                    or (zone.recovery and zone.recovery.vpsId == host_id)
                ),
                None,
            )
        )
        if not zone_id:
            native = next((config for config in MonitoringRepository(self.store).list() if config.enabled), None)
            zone_id = native.zoneId if native else None
        if not zone_id:
            raise DomainError("not_found", "VPS has no active collector")
        queries = expressions(host_id)
        query = " or ".join(
            f'label_replace(({expression}), "platform_metric", "{name}", "", ".*")'
            for name, (expression, _) in queries.items()
        )
        end = datetime.now(UTC).replace(microsecond=0)
        start = end - timedelta(seconds=seconds)
        step = max(step, math.ceil(seconds / 999))
        params = {"query": query}
        if not latest:
            params.update(
                start=int(start.timestamp()), end=int(end.timestamp()), step=step
            )
        response = self.queries.query_zone(
            zone_id,
            INFRASTRUCTURE_SCOPE,
            "metrics" if latest else "metrics/range",
            params,
        )
        if response.get("status") != "success":
            raise DomainError(
                "upstream_unavailable", "Mimir did not return a valid result"
            )
        points = {}
        for series in response.get("data", {}).get("result", []):
            name = series.get("metric", {}).get("platform_metric")
            values = [series.get("value")] if latest else series.get("values", [])
            points[name] = [sample for value in values if (sample := point(value))]
        return [
            MetricSeries(
                id="metric_"
                + hashlib.sha256(f"{host_id}:{name}".encode()).hexdigest()[:24],
                target={"type": "vps", "id": host_id},
                metric=name,
                unit=unit,
                aggregation="promql",
                fromAt=start,
                toAt=end,
                stepSeconds=step,
                points=(rows := points.get(name, [])),
                availability="available" if rows else "unavailable",
                missingReason=None if rows else "Нет измерений в Mimir",
                observedAt=rows[-1][0] if rows else end,
            )
            for name, (_, unit) in queries.items()
        ], step
