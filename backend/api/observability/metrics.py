"""VPS time series from persisted agent measurements; no synthetic chart values."""

from __future__ import annotations
from platform_backend.modules.observability import service
from fastapi import Depends, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool
from pydantic import AwareDatetime
from platform_backend.api.observability.responses import MetricSeriesList


def install_metrics_routes(app, store, auth):
    @app.get(
        "/api/v1/vps/{id}/metrics",
        dependencies=[Depends(auth)],
        tags=["vps-metrics"],
        response_model=MetricSeriesList,
    )
    def host_metrics(
        id: str,
        metrics: str = "cpu_usage_ratio,memory_used_bytes,disk_used_bytes",
        fromAt: AwareDatetime | None = None,
        toAt: AwareDatetime | None = None,
        stepSeconds: int = Query(15, ge=1, le=86400),
    ):
        return metric_response(
            service.vps_metrics(store, id, metrics, fromAt, toAt, stepSeconds)
        )

    @app.get("/api/v1/metrics", dependencies=[Depends(auth)], tags=["vps-metrics"])
    async def metrics(
        request: Request,
        targetType: str | None = None,
        targetId: str | None = None,
        metrics: str = "cpu_usage_ratio,memory_used_bytes,disk_used_bytes",
        fromAt: AwareDatetime | None = None,
        toAt: AwareDatetime | None = None,
        stepSeconds: int = Query(15, ge=1, le=86400),
    ):
        if targetType != "vps":
            raise HTTPException(422, "Only VPS metrics are implemented")
        if not targetId:
            raise HTTPException(422, "VPS targetId is required")
        return metric_response(
            await run_in_threadpool(
                service.vps_metrics, store, targetId, metrics, fromAt, toAt, stepSeconds
            )
        )


def metric_response(batch, *, source="agent"):
    series, step = batch
    values = {item.id: item.model_dump(mode="json") for item in series}
    return {
        "data": [{"type": "metricSeries", "id": key} for key in values],
        "entities": {"metricSeries": values},
        "meta": {
            "mock": False,
            "source": source,
            "timestampSource": "mimir" if source == "mimir" else "control-received-at",
            "stepSeconds": step,
            "maxPointsPerSeries": 1500,
            "sampleRowsLimit": 1000,
        },
    }
