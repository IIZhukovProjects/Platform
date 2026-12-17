"""Infrastructure state and durable public contracts."""

from typing import Literal
from pydantic import Field, JsonValue, model_validator
from pydantic import AwareDatetime
from .catalog import Entity, Name


class Sizing(Entity):
    cpu: float = Field(default=1, gt=0, le=64)
    memoryBytes: int = Field(default=1073741824, ge=134217728)
    diskBytes: int = Field(default=10737418240, ge=1073741824)


class NodeAssignment(Entity):
    clusterId: str
    vpsId: str
    address: str
    instanceId: str
    zone: str
    port: int
    memberRole: Literal["data", "witness"] = "data"
    cpu: float
    memoryBytes: int
    diskBytes: int
    state: Literal["reserved", "running", "stopped", "failed"] = "reserved"
    observedRole: str | None = None
    healthy: bool | None = None
    observedAt: AwareDatetime | None = None


class DeploymentPlan(Entity):
    clusterId: str
    clusterRevision: int
    assignments: list[NodeAssignment]
    backupTargetIds: list[str]
    warnings: list[str]
    specHash: str
    expiresAt: AwareDatetime
    approvedBy: str | None = None
    status: Literal["proposed", "approved", "expired"] = "proposed"
    restoreBackupId: str | None = None


class InfrastructureJob(Entity):
    clusterId: str
    actorId: str
    action: Literal[
        "relocate",
        "apply",
        "provision-resource",
        "create-grant",
        "revoke-grant",
        "backup",
        "restore",
        "observe",
        "stop",
        "start",
        "decommission",
        "copy-backup",
        "delete-backup-copy",
    ]
    status: Literal[
        "queued", "running", "succeeded", "failed", "outcome-unknown", "cancelled"
    ]
    requestedAt: AwareDatetime
    finishedAt: AwareDatetime | None = None
    error: str | None = None
    generation: int


class BackupTarget(Entity):
    name: Name
    kind: Literal["vps", "s3"] = "vps"
    vpsId: str | None = None
    resourceId: str | None = None
    directory: str = Field(default="default", pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    prefix: str = Field(
        default="platform-backups",
        max_length=512,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_/-]*$",
    )
    status: Literal["active", "archived"] = "active"

    @model_validator(mode="after")
    def destination(self):
        if self.kind == "vps":
            if not self.vpsId or self.resourceId:
                raise ValueError("VPS destination requires only vpsId")
        elif not self.resourceId or self.vpsId:
            raise ValueError("S3 destination requires only resourceId")
        if any(part in ("", ".", "..") for part in self.prefix.split("/")):
            raise ValueError("Invalid storage prefix")
        return self


class BackupPolicy(Entity):
    warnings: list[str] = Field(default_factory=list)
    clusterId: str
    enabled: bool = True
    hour: int = Field(default=3, ge=0, le=23)
    timezone: str = "UTC"
    keepLast: Literal[2, 3] = 3
    targetIds: list[str] = Field(min_length=1, max_length=8)
    nextRunAt: AwareDatetime


class BackupArtifact(Entity):
    clusterId: str
    sourceJobId: str
    keyRef: str
    status: Literal["running", "ready", "degraded", "failed", "expired"]
    consistency: Literal["consistent", "best-effort"]
    copies: dict[str, str] = Field(default_factory=dict)
    manifest: dict[str, JsonValue] = Field(default_factory=dict)
    lastRestoreAt: AwareDatetime | None = None
    verifiedAt: AwareDatetime | None = None
    expiresAt: AwareDatetime | None = None


class ResourceGrant(Entity):
    resourceId: str
    name: Name
    access: Literal["read", "write"]
    status: Literal["pending", "active", "revoking", "revoked", "failed"] = "pending"
    secretRef: str | None = None
    login: str | None = None
    externalId: str | None = None
