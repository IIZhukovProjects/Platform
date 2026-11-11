"""VPS time-series aggregation from retained observation records."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps import repository as vps_repository
from .models import MetricSeries

METRICS = {
    "cpu_usage_ratio": ("cpu", "usageRatio", "ratio"),
    "memory_used_bytes": ("memory", "usedBytes", "bytes"),
    "memory_available_bytes": ("memory", "availableBytes", "bytes"),
    "disk_used_bytes": ("disk", "usedBytes", "bytes"),
    "disk_free_bytes": ("disk", "freeBytes", "bytes"),
}


def vps_metrics(store, host_id, metrics, start, end, step):
    if not store.host(host_id):
        raise DomainError("not_found", "VPS not found")
    names = list(dict.fromkeys(metrics.split(",")))
    if not names or len(names) > len(METRICS) or set(names) - METRICS.keys():
        raise DomainError("invalid_input", "Unsupported VPS metric")
    end = end or datetime.now(timezone.utc)
    start = start or end - timedelta(hours=1)
    low, high = (start.timestamp(), end.timestamp())
    if not low < high or high - low > 31 * 86400:
        raise DomainError(
            "invalid_input", "Metric range must be positive and at most 31 days"
        )
    step = max(step, math.ceil((high - low) / 1500))
    rows = vps_repository.metric_observations(store, host_id, low, high)
    buckets = {name: {} for name in names}
    latest = None
    for row in reversed(rows):
        observed = json.loads(row["payload"])
        if not any((key in observed for key in ("cpu", "memory", "disk"))):
            continue
        timestamp = row["received_at"]
        latest = timestamp
        bucket = min(1499, int((timestamp - low) // step))
        for name in names:
            parent, key, _ = METRICS[name]
            value = observed.get(parent, {}).get(key)
            if type(value) in (int, float) and math.isfinite(value):
                buckets[name].setdefault(bucket, []).append(value)
    result = {}
    for name in names:
        points = [
            (
                datetime.fromtimestamp(low + bucket * step, timezone.utc),
                sum(values) / len(values),
            )
            for bucket, values in sorted(buckets[name].items())
        ]
        identity = (
            "metric_" + hashlib.sha256((host_id + ":" + name).encode()).hexdigest()[:24]
        )
        value = MetricSeries(
            id=identity,
            target={"type": "vps", "id": host_id},
            metric=name,
            unit=METRICS[name][2],
            aggregation="avg",
            fromAt=start,
            toAt=end,
            stepSeconds=step,
            points=points,
            availability="available" if points else "unavailable",
            missingReason=None if points else "no_samples_in_retained_history",
            observedAt=datetime.fromtimestamp(latest, timezone.utc) if latest else end,
        )
        result[identity] = value
    return (list(result.values()), step)
