"""vps domain models; no HTTP or mock dependencies."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SecretStr,
    model_validator,
)
from platform_backend.common.models import (
    Count,
    Error,
    Health,
    Id,
    MissingMetric,
    Model,
    OperationStatus,
    Ratio,
)


class VpsRegion(Model):
    code: str
    name: str
    countryCode: str


class VpsAddresses(Model):
    publicIpv4: str | None
    publicIpv6: str | None
    privateIpv4: str | None


class VpsOs(Model):
    name: str
    version: str
    architecture: str


class VpsCapacity(Model):
    cpuCores: Count
    memoryBytes: Count
    diskBytes: Count


class VpsUsage(Model):
    cpuRatio: Ratio
    memoryUsedBytes: Count
    diskUsedBytes: Count
    observedAt: AwareDatetime | None


class VpsSsh(Model):
    host: str
    port: Count
    username: str
    credentialRef: str | None
    hostKeyFingerprint: str | None
    hostKeyState: str


class VpsRuntime(Model):
    dockerVersion: str | None
    composeVersion: str | None


class VpsObservation(Model):
    observedAt: AwareDatetime | None
    freshness: Literal["fresh", "stale", "unknown"]
    staleAfterSeconds: Count
    source: str


class TerminalSession(Model):
    id: Id
    vpsId: Id
    userId: Id
    status: str
    websocketPath: str
    expiresAt: AwareDatetime
    createdAt: AwareDatetime
    startedAt: AwareDatetime | None
    finishedAt: AwareDatetime | None
    recordingEnabled: bool
    error: Error | None


class Vps(Model):
    id: Id
    name: str
    providerIntegrationId: Id | None
    providerName: str
    providerServerId: Id | None
    region: VpsRegion | None
    addresses: VpsAddresses
    os: VpsOs | None
    capacity: VpsCapacity | None
    usage: VpsUsage | None
    availability: Literal["reachable", "unreachable", "unknown"]
    preparationState: Literal["unprepared", "preparing", "ready", "failed"]
    maintenance: bool
    schedulingEnabled: bool
    ssh: VpsSsh
    runtime: VpsRuntime | None
    uptimeSeconds: Count | None
    runningInstanceCount: Count | None
    labels: dict[str, str]
    lastSeenAt: AwareDatetime | None
    observation: VpsObservation
    lastOperationId: Id | None
    createdAt: AwareDatetime
    updatedAt: AwareDatetime
    revision: Count
    allowedActions: list[str]


from platform_backend.common.models import ReadModel


class AgentView(ReadModel):
    id: str
    hostId: str
    remoteIdentity: str | None
    desiredVersion: str
    observedVersion: str | None
    status: Literal[
        "unknown", "ready", "outdated", "offline", "revoked", "needs_attention"
    ]
    desiredStatus: Literal["active", "revoked"]
    freshness: Literal["unknown", "fresh", "stale"]
    configurationDrift: Literal["unknown", "pending", "in-sync"]
    lastSeenAt: AwareDatetime | None
    credentialGeneration: int = Field(ge=1)
    desiredConfigGeneration: int = Field(ge=0)
    appliedConfigGeneration: int = Field(ge=0)
    revision: int = Field(ge=1)


class ConfigurationView(ReadModel):
    id: str
    generation: int = Field(ge=1)
    spec: dict[str, JsonValue]
    createdAt: AwareDatetime


class HostConfigurationView(ReadModel):
    vpsId: str
    revision: int
    desiredGeneration: int
    appliedGeneration: int
    desired: ConfigurationView | None
    agent: AgentView


AGENT_VERSION = "0.2.7"


class HostKeyConfirmation(Model):
    challengeId: str
    fingerprint: str


class SshConnectionChange(Model):
    host: str | None = None
    port: int | None = None
    username: str | None = None
    password: SecretStr | None = None
    privateKey: SecretStr | None = None


class HostChange(Model):
    name: str | None = Field(default=None, pattern="^[a-z][a-z0-9-]{0,48}$")
    labels: dict[str, str] | None = None
    maintenance: bool | None = None
    schedulingEnabled: bool | None = None


class DetachCommand(Model):
    planId: str
    instanceDisposition: Literal["retain", "stop-owned"]
    confirmName: str


class CancelCommand(Model):
    reason: str = Field(default="", max_length=1000)
