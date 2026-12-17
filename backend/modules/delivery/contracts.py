"""Versioned codegen output and the control plane's desired deployment state."""

from typing import Annotated, Literal

from platform_backend.common.models import Model
from pydantic import Field, JsonValue, model_validator

Key = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
Port = Annotated[int, Field(ge=1, le=65535)]
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
Args = Annotated[list[str], Field(min_length=1, max_length=64)]


class Image(Model):
    reference: str = Field(pattern=r"^[a-zA-Z0-9.:/_-]+@sha256:[0-9a-f]{64}$")
    architecture: Literal["amd64", "arm64"]


class SecretReference(Model):
    secretRef: dict[Literal["id"], str | None]


class Command(Model):
    command: Args
    environment: list[str] = Field(default_factory=list)


class Migration(Command):
    directory: str
    access: Literal["schema-owner"]


class Dependency(Model):
    resource: Key
    access: Literal["read", "read-only", "read-write", "write"]
    environment: list[str]
    database: Key | None = None
    migrations: Migration | None = None


class Telemetry(Model):
    signals: list[Literal["logs", "metrics", "traces"]]
    environment: list[str]


class Component(Model):
    key: Key
    kind: Literal["app", "service"]
    manifestPath: str
    image: Image
    httpPort: Port
    readiness: str = Field(pattern=r"^/[a-zA-Z0-9/_-]*$")
    clients: dict[str, Key] = Field(default_factory=dict)
    egress: dict[Key, Key] = Field(default_factory=dict)
    resources: dict[Literal["postgres", "s3", "kv"], Dependency] = Field(
        default_factory=dict
    )
    observability: Telemetry | None = None
    initialize: Command | None = None
    schema_: dict[str, JsonValue] | None = Field(None, alias="schema")
    cpuCores: float = Field(default=0.10, gt=0, le=64)
    memoryReservationBytes: int = Field(default=33554432, ge=16777216)
    memoryBytes: int = Field(default=268435456, ge=16777216, le=68719476736)


class Placement(Model):
    machines: int = Field(ge=1, le=32)
    datacenters: int = Field(ge=1, le=32)


class WorkloadResources(Model):
    cpuCores: float = Field(gt=0, le=64)
    memoryMiB: int = Field(ge=16, le=65536)
    diskMiB: int = Field(gt=0, le=16777216)


class Workload(Model):
    instances: int = Field(ge=1, le=128)
    placement: Placement
    resources: WorkloadResources | None = None

    @model_validator(mode="after")
    def feasible(self):
        if not self.placement.datacenters <= self.placement.machines <= self.instances:
            raise ValueError("Invalid placement constraints")
        return self


class Route(Model):
    pathPrefix: str
    target: Key
    targetKind: Literal["app", "service"]
    port: Port


class Hostname(Model):
    hostname: str
    tls: Literal["disabled", "automatic"]
    routes: list[Route]


class ReleaseEnvironment(Model):
    enabled: bool
    strategy: Literal["rolling"]
    workloads: dict[Key, Workload]
    variables: dict[Key, dict[str, str | SecretReference]]
    ingress: list[Hostname] = Field(default_factory=list)


class Manifest(Model):
    apiVersion: Literal["platform.iizhukov.dev/v1alpha1"]
    components: dict[Key, Component]
    environments: dict[Literal["test", "prod"], ReleaseEnvironment]
    resources: dict[Key, dict[str, JsonValue]]


class TargetSettings(Model):
    hosts: list[str] = Field(default_factory=list, max_length=32)
    placementMode: Literal["auto", "manual"] = "auto"
    resources: dict[str, str] = Field(default_factory=dict)
    secrets: dict[str, str] = Field(default_factory=dict)
    ingressPoolId: str | None = None
    publicIpIngress: bool = False
    observabilityZoneId: str | None = None

    @model_validator(mode="before")
    @classmethod
    def legacy_hosts(cls, value):
        if isinstance(value, dict) and "placementMode" not in value and "hosts" in value:
            return {**value, "placementMode": "manual"}
        return value

    @model_validator(mode="after")
    def unique(self):
        if len(self.hosts) != len(set(self.hosts)):
            raise ValueError("VPS selections must be unique")
        if self.placementMode == "manual" and not self.hosts:
            raise ValueError("Manual placement requires VPS IDs in hosts")
        if self.placementMode == "auto" and self.hosts:
            raise ValueError("Automatic placement does not accept manual hosts")
        return self


class ReplicaPlacement(Model):
    component: Key
    vpsId: str
    ordinal: int
    replaces: str | None = None
    resources: WorkloadResources | None = None


class Endpoint(Model):
    id: str
    component: Key
    serviceId: str
    vpsId: str
    ip: str
    port: Port
    releaseId: str
    image: Image
    resources: WorkloadResources | None = None
    containerPort: Port | None = None


class Gateway(Model):
    vpsId: str
    ip: str
    port: Port


class ObservedPort(Model):
    containerPort: Port
    port: int = Field(ge=1024, le=65535)

    @model_validator(mode="after")
    def application_port(self):
        if self.port in {1111, 18880}:
            raise ValueError("Reserved infrastructure port")
        return self


class RuntimeObservation(Model):
    id: str
    containerId: str | None = None
    running: bool
    ip: str | None = None
    portConflict: bool = False
    ports: list[ObservedPort] = Field(max_length=16)
    relocation: "RelocationProof | None" = None

    def publication(self, target):
        ports = [p.port for p in self.ports if p.containerPort == target]
        if not self.running or len(ports) != 1:
            raise ValueError("Workload has no unique running publication")
        return self.ip, ports[0]


class RelocationProof(Model):
    safe: bool
    reasons: list[str] = Field(max_length=16)
    imageId: Digest
    imageReference: str


class ActiveEnvironment(Model):
    releaseId: str
    deploymentId: str
    instances: list[Endpoint]
    gateway: Gateway
    configurationRevision: int | None = None


class Reservation(Model):
    cpu: float = Field(ge=0)
    memory: int = Field(ge=0)
    disk: int = Field(ge=0)


class RelocationCandidate(Model):
    vpsId: str
    failureDomain: str
    architecture: str
    observedAt: float
    staleAfterSeconds: int = 180
    observedFree: Reservation = Field(description="Observation headroom: idle CPU cores, available RAM bytes, free disk bytes; not reserved usage")
    admissionFree: Reservation = Field(description="Conservative headroom after active workload quotas and other pending reservations")
    additionalReservation: Reservation = Field(description="Peak additional rolling-start quota; old replicas remain until healthy")
    predictedFree: Reservation = Field(description="Admission headroom minus additional reservation; estimate from the named observation")


class HostDecision(Model):
    vpsId: str
    eligible: bool
    reason: str


class Plan(Model):
    migrationId: str | None = None
    id: str
    applicationId: str
    environmentId: str
    releaseId: str
    baseRevision: int
    configurationRevision: int
    fingerprint: str
    previous: ActiveEnvironment | None
    reservations: dict[str, Reservation] = Field(default_factory=dict)
    placement: list[ReplicaPlacement]
    services: dict[Key, str]
    errors: list[str]
    expiresAt: float
    placementMode: Literal["auto", "manual"] = "manual"
    autoHosts: list[str] | None = None
    hostDecisions: list[HostDecision] = Field(default_factory=list)
    rollback: bool = False
    schemaCompatible: bool = False
    kind: Literal["deploy", "relocate"] = "deploy"
    targetHosts: list[str] | None = None
    originalHosts: list[str] | None = None
    originalPlacementMode: Literal["auto", "manual"] = "manual"
    candidates: list[RelocationCandidate] = Field(default_factory=list)
    residualGatewayVpsId: str | None = None
    gatewayTargetVpsId: str | None = None
    gatewaySourceProof: RuntimeObservation | None = None
    requestedBy: str | None = None
    sourceProofs: dict[str, RuntimeObservation] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
