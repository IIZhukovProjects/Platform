"""observability domain models; no HTTP or mock dependencies."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class ZonePlacement(Model):
    vpsId: Id
    failureDomain: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]


class ObservabilityZone(Model):
    id: Id
    name: Annotated[str, Field(min_length=1, max_length=120)]
    primary: ZonePlacement
    recovery: ZonePlacement | None = None
    status: Literal["pending", "deploying", "deployed", "needs_attention"]
    createdAt: AwareDatetime
    grafanaPublicUrl: str | None = None
    ingestionMode: Literal['two-receipt', 'available-site'] = 'two-receipt'
    revision: int = Field(default=1, ge=1)


class ZoneDeployment(Model):
    site: Literal["primary", "recovery"]
    vpsId: Id
    operationId: Id
    status: OperationStatus
    generation: Count | None = None
    grafanaUrl: str | None = None
    otlpUrl: str | None = None
    dnsName: str | None = None


class HostCollector(Model):
    vpsId: Id
    zoneId: Id
    generation: Count
    enabled: bool
    operationId: Id
    status: OperationStatus
    collectionTransport: Literal['wireguard', 'icmp'] = 'wireguard'
    lastSampleAt: AwareDatetime | None = None
    relayError: str | None = None


class ObservabilityWorkload(Model):
    id: Id
    applicationId: Id
    environmentId: Id
    serviceId: Id
    zoneId: Id | None
    revoked: bool


class ObservabilityRuntime(Model):
    zoneId: Id
    expiresAt: AwareDatetime
    endpoints: list[str]
    fallbackEndpoints: list[str] = Field(default_factory=list)
    dnsServers: list[str] = Field(default_factory=list)
    environment: dict[str, str]


class ProjectObservabilityZone(Model):
    projectId: Id
    zoneId: Id | None
    zoneName: str | None = None
    grafanaPublicUrl: str | None = None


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


class MetricWidgetDefinition(Model):
    title: Annotated[str, Field(min_length=1, max_length=120)]
    query: Annotated[str, Field(min_length=1, max_length=4096)]
    seconds: Annotated[int, Field(ge=60, le=86400)] = 3600
    step: Annotated[int, Field(ge=1, le=86400)] = 60
    unit: Literal["number", "ratio", "percent", "bytes", "seconds"] = "number"
    kind: Literal["line", "value"] = "line"

    @model_validator(mode="after")
    def validate_query(self):
        if not self.title.strip() or not self.query.strip():
            raise ValueError("Title and query are required")
        if self.kind == "line" and self.seconds // self.step >= 1000:
            raise ValueError("Increase the step to keep the range under 1000 samples")
        return self


class MetricWidget(MetricWidgetDefinition):
    id: Id
    projectId: Id
    revision: int


TelegramTokenSecretRef = Annotated[str, Field(pattern=r"^sec_[a-f0-9]{32}$")]


class MonitoringConfiguration(Model):
    zoneId: Id
    vpsId: Id
    platformProjectId: Id | None = None
    platformApiVpsIds: list[Id] = Field(default_factory=list)
    generation: int = Field(ge=1)
    enabled: bool = True
    telegramConfigured: bool = True
    telegramEnabled: bool = True
    telegramTokenSecretRef: TelegramTokenSecretRef | None = None
    telegramSecretVersion: int | None = Field(default=None, ge=1)
    telegramEnablePendingRevision: int | None = Field(default=None, ge=1)
    telegramRevision: int = Field(default=0, ge=0)
    telegramAppliedRevision: int = Field(default=0, ge=0)
    telegramError: str | None = None
    telegramSiteRevisions: dict[str, int] = Field(default_factory=dict)
    telegramSiteErrors: dict[str, str] = Field(default_factory=dict)
    catalogDigest: str | None = None
    hostCollectorGeneration: int | None = Field(default=None, ge=1)
