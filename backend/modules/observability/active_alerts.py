"""Read the current native Prometheus alert state from an authorized tenant."""

import hashlib
import json
from datetime import datetime
from typing import Literal
from urllib.parse import quote, urlencode

from platform_backend.common.errors import DomainError
from platform_backend.common.models import Model

from .host_metrics import point
from .otlp_gateway import INFRASTRUCTURE_SCOPE

HOST_RULES = (
    "VPSUnavailable", "CollectorNoSamples", "CollectorUnavailable", "VPSHighCPU",
    "VPSHighMemory", "VPSDiskAlmostFull", "LogCollectorUnavailable",
    "LogsDiscarded", "LogDiscoveryFailing",
)
SEVERITY = {"critical": 0, "warning": 1}
RESOURCE_LABELS = {
    "projectId": "platform_project_id", "applicationId": "platform_application_id",
    "environmentId": "platform_environment_id", "serviceId": "platform_service_id",
    "instanceId": "platform_instance_id", "vpsId": "platform_vps_id",
    "clusterId": "platform_cluster_id", "poolId": "platform_pool_id", "device": "device",
}


class ActiveAlert(Model):
    id: str
    name: str
    severity: Literal["critical", "warning"]
    state: Literal["firing"]
    observedAt: datetime
    firedAt: datetime | None = None
    projectId: str | None = None
    applicationId: str | None = None
    environmentId: str | None = None
    serviceId: str | None = None
    instanceId: str | None = None
    vpsId: str | None = None
    clusterId: str | None = None
    poolId: str | None = None
    device: str | None = None
    href: str
    grafanaUrl: str | None = None


def project_scope(zones, actor, project_id, service_id=None):
    zone_id = zones.assignment(actor, project_id).zoneId
    if zone_id is None:
        raise DomainError("not_found", "Project has no observability zone")
    if service_id is not None:
        service = zones.projects.one("services", service_id)
        application = zones.projects.one("applications", service.applicationId)
        if application.projectId != project_id:
            raise DomainError("not_found", "Service does not belong to this project")
    return zone_id


def alert_order(alert):
    return -(alert.firedAt or alert.observedAt).timestamp(), SEVERITY[alert.severity], alert.id


def read_active_alerts(queries, zone_id, *, project_id=None, service_id=None, host_id=None):
    """Use only after checking caller scope. Notification consumers can reuse the full result."""
    if (project_id is None) == (host_id is None) or (service_id is not None and project_id is None):
        raise ValueError("An exact project or VPS alert scope is required")
    labels = ({"platform_project_id": project_id} if project_id is not None
              else {"platform_vps_id": host_id, "platform_project_id": ""})
    if service_id is not None:
        labels["platform_service_id"] = service_id
    filters = [f"{name}={json.dumps(value)}" for name, value in labels.items()]
    filters.extend(('alertstate="firing"', 'severity=~"critical|warning"'))
    if host_id is not None:
        filters.append('alertname=~"' + "|".join(HOST_RULES) + '"')
    expression = "timestamp(ALERTS{" + ",".join(filters) + "})"
    data = queries.query_zone(zone_id, project_id or INFRASTRUCTURE_SCOPE, "metrics", {"query": expression})
    vector = data.get("data", {}) if isinstance(data, dict) and data.get("status") == "success" else {}
    if not isinstance(vector, dict) or vector.get("resultType") != "vector" or not isinstance(vector.get("result"), list):
        raise DomainError("upstream_unavailable", "Invalid active alerts response")
    alerts = {}
    for row in vector["result"]:
        metric = row.get("metric", {}) if isinstance(row, dict) else {}
        if (not isinstance(metric, dict) or any(not isinstance(value, str) for value in metric.values())
                or any(metric.get(name, "") != value for name, value in labels.items())):
            continue
        name, state = metric.get("alertname"), metric.get("alertstate")
        severity = metric.get("severity")
        if not isinstance(name, str) or not name or state != "firing" or severity not in SEVERITY:
            continue
        if host_id is not None and name not in HOST_RULES:
            continue
        value = row.get("value")
        sample = point((value[1], 1)) if isinstance(value, list) and len(value) == 2 else None
        if sample is None:
            continue
        resource = {key: metric.get(label) or None for key, label in RESOURCE_LABELS.items()}
        # A service replica already has a stable catalog ID. For public probes
        # without one, the instance label distinguishes endpoint alerts.
        instance = None if resource["instanceId"] else metric.get("instance")
        identity = hashlib.sha256(json.dumps([zone_id, name, resource, instance], sort_keys=True).encode()).hexdigest()
        href = "/vps/" + quote(host_id, safe="") + "/metrics" if host_id else (
            "/projects/" + quote(project_id, safe="") + "/observability"
        )
        selection = {"alert": identity}
        if resource["serviceId"]:
            selection["serviceId"] = resource["serviceId"]
        alert = ActiveAlert(
            id=identity, name=name, severity=severity, state=state,
            observedAt=sample[0], href=href + "?" + urlencode(selection), **resource,
        )
        if identity not in alerts or alert_order(alert) < alert_order(alerts[identity]):
            alerts[identity] = alert
    return sorted(alerts.values(), key=alert_order)


class ActiveAlerts:
    def __init__(self, queries, host_metrics):
        self.queries = queries
        self.host_metrics = host_metrics

    def project(self, actor, project_id, service_id=None):
        zone_id = project_scope(self.queries.zones, actor, project_id, service_id)
        return read_active_alerts(self.queries, zone_id, project_id=project_id, service_id=service_id)[:5]

    def host(self, actor, host_id):
        zone_id = self.host_metrics.authorized_zone(actor, host_id)
        return read_active_alerts(self.queries, zone_id, host_id=host_id)[:5]
