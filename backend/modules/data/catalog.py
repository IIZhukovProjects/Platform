"""Current data catalog contracts. Values and SQL inputs never appear in metadata."""

from typing import Annotated, Literal
from pydantic import AwareDatetime, Field, JsonValue, model_validator, model_serializer
from platform_backend.common.models import Id, Model

Name = Annotated[str, Field(min_length=1, max_length=128, pattern=r".*\S.*")]
Kind = Literal["postgresql", "s3", "kv"]


class Scope(Model):
    projectId: Id
    applicationId: Id | None = None
    environmentId: Id | None = None
    serviceId: Id | None = None

    @model_validator(mode="after")
    def validate_application(self):
        if (self.environmentId or self.serviceId) and not self.applicationId:
            raise ValueError("applicationId is required for service/environment scope")
        return self


class Entity(Model):
    id: Id
    revision: int = Field(ge=1)
    createdAt: AwareDatetime
    updatedAt: AwareDatetime


class Cluster(Entity):
    name: Name
    kind: Kind
    engine: Literal["postgresql", "garage", "valkey", "s3-compatible"]
    management: Literal["managed", "external"]
    description: str = ""
    profile: Literal["single", "replicated", "ha"] = "single"
    phase: Literal[
        "draft",
        "registered",
        "provisioning",
        "ready",
        "degraded",
        "stopped",
        "failed",
        "archived",
    ]
    lastObservedAt: AwareDatetime | None = None
    generation: int = 0
    adminConnectionId: str | None = None
    bindings: list[Scope] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    allowedActions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def match_engine(self):
        allowed = {
            "postgresql": {"postgresql"},
            "s3": {"garage", "s3-compatible"},
            "kv": {"valkey"},
        }
        if (
            self.profile
            not in {
                "postgresql": {"single", "ha"},
                "s3": {"single", "replicated"},
                "kv": {"single", "ha"},
            }[self.kind]
        ):
            raise ValueError("Profile does not match storage kind")
        if self.engine not in allowed[self.kind]:
            raise ValueError("Cluster kind and engine must match")
        return self


class Connection(Entity):
    clusterId: Id
    name: Name
    purpose: Literal["browsing-read", "browsing-write", "administration"]
    fallbackHosts: list[str] = Field(default_factory=list)
    sentinelHosts: list[str] = Field(default_factory=list)
    sentinelPort: int | None = None
    sentinelName: str | None = None
    host: Annotated[
        str, Field(min_length=1, max_length=253, pattern=r"^[a-zA-Z0-9_.:-]+$")
    ]
    port: int = Field(ge=1, le=65535)
    database: Name
    tlsMode: Literal["verify-full", "require", "disable"] = "verify-full"
    credentialRef: Id
    region: str = "garage"
    status: Literal["unchecked", "available", "failed"] = "unchecked"
    lastCheckedAt: AwareDatetime | None = None


class Resource(Entity):
    clusterId: Id
    kind: Literal["postgresql-database", "s3-bucket", "kv-namespace"]
    name: Name
    lifecycle: Literal["managed", "discovered"] = "discovered"
    status: Literal["registered", "archived"] = "registered"
    readConnectionId: Id | None = None
    writeConnectionId: Id | None = None
    platformInternal: bool = False
    publicRead: bool = False
    bindings: list[Scope] = Field(default_factory=list)
    allowedActions: list[str] = Field(default_factory=list)


class AccessJob(Model):
    id: Id
    resourceId: Id
    actorId: str
    action: Literal[
        "introspect",
        "query",
        "rows",
        "mutations",
        "objects.list",
        "objects.preview",
        "objects.mutate",
        "objects.transfer",
        "keys.scan",
        "keys.read",
        "keys.mutate",
    ]
    write: bool
    requiredPermission: Literal['data.content.write', 'data.content.delete'] | None = None
    status: Literal[
        "queued",
        "running",
        "succeeded",
        "failed",
        "cancel-requested",
        "cancelled",
        "outcome-unknown",
    ]
    requestedAt: AwareDatetime
    finishedAt: AwareDatetime | None = None
    expiresAt: AwareDatetime | None = None
    error: str | None = None
    resultAvailable: bool = False

    @model_serializer(mode='wrap')
    def omit_legacy_permission(self, handler):
        value = handler(self)
        if self.requiredPermission is None:
            value.pop('requiredPermission', None)
        return value


class InfraJob(Model):
    id: Id
    clusterId: Id
    status: Literal["queued", "running", "succeeded", "failed", "outcome-unknown"]
    action: str
    requestedAt: AwareDatetime


class DataAudit(Model):
    id: Id
    actorId: str
    entityId: Id
    action: str
    createdAt: AwareDatetime
    jobId: str | None = None


class PlacementPlan(Entity):
    clusterId: Id
    assignments: list[dict[str, JsonValue]]
    specHash: str
    expiresAt: AwareDatetime
    status: Literal["proposed", "approved", "expired"]


class BackupDestination(Entity):
    name: Name
    vpsId: Id
    directory: str


class ClusterBackupPolicy(Model):
    clusterId: Id
    enabled: bool = False
    schedule: str = "0 3 * * *"
    timezone: str = "UTC"
    keepLast: Literal[2, 3] = 3
    targetIds: list[Id] = Field(default_factory=list)


class BackupCopyState(Model):
    targetId: Id
    status: Literal["pending", "copying", "verified", "failed"]
    checksum: str | None = None


class ClusterBackup(Entity):
    clusterId: Id
    status: Literal["running", "ready", "degraded", "failed"]
    copies: list[BackupCopyState]
    consistency: Literal["consistent", "best-effort"]


class ResultColumn(Model):
    name: str
    typeOid: int | None = None


class DataResult(Model):
    cursor: str | None = None
    key: str | None = None
    type: str | None = None
    value: JsonValue = None
    ttlMs: int | None = None
    token: str | None = None
    size: int | None = None
    contentBase64: str | None = None
    contentType: str | None = None
    etag: str | None = None
    url: str | None = None
    fields: dict[str, str] | None = None
    headers: dict[str, str] | None = None
    expiresIn: int | None = None
    method: str | None = None
    columns: list[ResultColumn] = Field(default_factory=list)
    rows: list[list[JsonValue]] = Field(default_factory=list)
    truncated: bool = False
    rowCount: int | None = None
    affectedRows: int | None = None
    nextOffset: int | None = None
    primaryKey: list[str] = Field(default_factory=list)
    nextKey: dict[str, JsonValue] | None = None
    nextCursor: str | None = None
    paginationMode: Literal['keyset', 'unavailable'] | None = None
    paginationReason: Literal[
        'no_primary_key', 'missing_page_boundary', 'unsupported_key_type', 'cursor_too_large',
    ] | None = None
    editable: bool = False
