"""Publish small infrastructure samples on the existing OTLP path."""

import logging
import math
import time

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
)

from platform_backend.infrastructure.http import create_http_client
from .otlp_gateway import issue_host_token
from .repository import ZoneRepository, INGEST_BUNDLE_VERSION, ingestion_port

log = logging.getLogger(__name__)


class InfrastructureMetrics:
    def __init__(self, store):
        self.store = store
        self.zones = ZoneRepository(store)

    def emit(self, labels, gauges, counters=None):
        """Telemetry may fail independently of provisioning and health checks."""
        try:
            zone = next(
                (
                    row
                    for row in self.zones.list()
                    if row.name == self.store.config.grafana_zone_name
                ),
                None,
            )
            if zone is None:
                return
            endpoints = [
                row
                for row in self.zones.deployment_records(zone.id)
                if self.zones.applied_version(row, self.store.get_job(row["job_id"]))
                >= INGEST_BUNDLE_VERSION
            ]
            if not endpoints:
                return
            key = bytes.fromhex(self.zones.signing_key(zone.id))
            body = metric_request(labels, gauges, counters or {}).SerializeToString()
            headers = {
                "Authorization": "Bearer "
                + issue_host_token(key, "platform-infrastructure-worker"),
                "Content-Type": "application/x-protobuf",
            }
            with create_http_client(timeout=4, connect_timeout=2) as client:
                for row in endpoints:
                    try:
                        address = row["mesh_ip"]
                        port = ingestion_port(row["id"])
                        response = client.post(
                            f"http://{address}:{port}/v1/metrics",
                            content=body,
                            headers=headers,
                        )
                        if response.is_success:
                            return
                    except Exception:
                        continue
            log.debug("Infrastructure metric batch was not accepted")
        except Exception:
            log.debug("Infrastructure metric batch could not be built")


def metric_request(labels, gauges, counters):
    request = ExportMetricsServiceRequest()
    group = request.resource_metrics.add().scope_metrics.add()
    group.scope.name = "platform.infrastructure"
    seen_at = time.time_ns()
    for values, cumulative in ((gauges, False), (counters, True)):
        for name, value in values.items():
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                continue
            metric = group.metrics.add(name=name)
            if cumulative:
                metric.sum.aggregation_temporality = 2  # Cumulative
                metric.sum.is_monotonic = True
                points = metric.sum.data_points
            else:
                points = metric.gauge.data_points
            point = points.add(time_unix_nano=seen_at, as_double=float(value))
            for key, label in labels.items():
                point.attributes.add(key=key).value.string_value = str(label)
    return request
