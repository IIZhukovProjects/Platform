"""observability domain models; no HTTP or mock dependencies."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class AlertTarget(Model):
    type: str
    id: Id

class AlertValue(Model):
    metric: str
    current: float
    threshold: float
    unit: str

class AlertObservation(Model):
    observedAt: AwareDatetime
    freshness: Literal['fresh', 'stale', 'unknown']
    staleAfterSeconds: Count
    source: str

class AlertAcknowledgement(Model):
    byUserId: str | None
    at: AwareDatetime | None
    comment: str | None

class AuditEventActor(Model):
    kind: str
    userId: Id | None

class AuditEventTarget(Model):
    type: str
    id: Id

class AuditEventChangesItem(Model):
    path: str
    before: JsonValue
    after: JsonValue

class NotificationTarget(Model):
    type: str
    id: Id

class MetricSeriesTarget(Model):
    type: str
    id: Id

class LogEntry(Model):
    id: Id
    timestamp: AwareDatetime
    level: str
    source: str
    projectId: Id
    applicationId: Id
    environmentId: Id
    serviceId: Id
    instanceId: Id
    vpsId: Id
    operationId: str | None
    stepId: str | None
    traceId: Id
    spanId: Id
    message: str
    attributes: dict[str, JsonValue]
    redacted: bool

class Alert(Model):
    id: Id
    source: str
    externalId: str | None
    fingerprint: str
    target: AlertTarget
    projectId: str | None
    applicationId: str | None
    environmentId: str | None
    severity: Literal['info', 'warning', 'critical']
    status: Literal['pending', 'firing', 'resolved']
    title: str
    message: str
    value: AlertValue
    startsAt: AwareDatetime
    endsAt: AwareDatetime | None
    lastEvaluatedAt: AwareDatetime
    observation: AlertObservation
    acknowledgement: AlertAcknowledgement
    allowedActions: list[str]

class AuditEvent(Model):
    id: Id
    timestamp: AwareDatetime
    actor: AuditEventActor
    action: str
    target: AuditEventTarget
    projectId: Id | None
    outcome: str
    requestId: Id | None
    operationId: Id | None
    changes: list[AuditEventChangesItem]
    reason: str | None
    details: dict[str, JsonValue] = Field(default_factory=dict)

class Notification(Model):
    id: Id
    userId: Id
    alertId: Id
    kind: str
    severity: Literal['info', 'warning', 'critical']
    title: str
    body: str
    target: NotificationTarget
    createdAt: AwareDatetime
    readAt: AwareDatetime | None

class MetricSeries(Model):
    id: Id
    target: MetricSeriesTarget
    metric: str
    unit: str
    aggregation: str
    fromAt: AwareDatetime
    toAt: AwareDatetime
    stepSeconds: Count
    points: list[tuple[AwareDatetime, float | None]]
    availability: str
    missingReason: str | None
    observedAt: AwareDatetime
