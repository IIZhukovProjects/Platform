"""Bounded HTTP RED/process metrics, independent of application requests and DB writes."""

import hmac
import json
import logging
from opentelemetry.trace import get_current_span
from time import perf_counter
from fastapi import HTTPException, Request, Response
from prometheus_client import CollectorRegistry, Gauge, Histogram, ProcessCollector, generate_latest, CONTENT_TYPE_LATEST
from platform_backend.modules.observability.repository import MonitoringRepository


class HTTPMetrics:
    def __init__(self):
        self.registry = CollectorRegistry()
        ProcessCollector(registry=self.registry)
        labels = ("http_request_method", "http_route", "http_response_status_code")
        self.duration = Histogram("http_server_request_duration", "HTTP response duration", labels,
                                  buckets=(.005,.01,.025,.05,.1,.25,.5,1,2.5,5,10,30), registry=self.registry)
        self.active = Gauge("http_server_active_requests", "Active HTTP requests", registry=self.registry)


class HTTPMetricsMiddleware:
    def __init__(self, app, metrics):
        self.app, self.metrics = app, metrics

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in ("/internal/metrics", "/healthz", "/readyz"):
            return await self.app(scope, receive, send)
        started, status = perf_counter(), 500
        self.metrics.active.inc()
        async def response(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)
        try:
            await self.app(scope, receive, response)
        finally:
            method = scope.get("method", "OTHER")
            if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
                method = "OTHER"
            route = getattr(scope.get("route"), "path", scope.get("platform.metric_route", "unmatched"))
            self.metrics.duration.labels(method, route, str(status)).observe(perf_counter() - started)
            self.metrics.active.dec()
            if status >= 500:
                context = get_current_span().get_span_context()
                details = {"event": "http.request.failed", "method": method, "route": route,
                           "status": status, "duration_ms": round((perf_counter() - started) * 1000, 1)}
                if context.is_valid:
                    details.update(trace_id=f"{context.trace_id:032x}", span_id=f"{context.span_id:016x}")
                logging.getLogger("platform.http").error(json.dumps(details, ensure_ascii=False))


def install_metrics(app, store):
    metrics = HTTPMetrics()
    app.add_middleware(HTTPMetricsMiddleware, metrics=metrics)

    @app.get("/internal/metrics", include_in_schema=False)
    def scrape(request: Request):
        authorization = request.headers.get("authorization", "")
        candidate = authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
        allowed = False
        repository = MonitoringRepository(store)
        for config in repository.list():
            if config.enabled:
                expected = repository.credentials(config.zoneId).get("metricsToken", "")
                allowed |= bool(expected) and hmac.compare_digest(candidate.encode(), expected.encode())
        if not allowed:
            raise HTTPException(401, "Monitoring credential required")
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST,
                        headers={"Cache-Control": "no-store"})
    return metrics
