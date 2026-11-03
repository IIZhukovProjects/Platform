"""delivery domain models; no HTTP or mock dependencies."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class BuildToolchain(Model):
    codegenVersion: str
    runnerVersion: str
    lockDigest: str

class BuildChecksItem(Model):
    name: str
    status: str
    artifactIds: list[Id]

class ArtifactLocation(Model):
    registryIntegrationId: Id
    repository: str

class ConfigurationVersionServiceOverridesItemPlacementItem(Model):
    vpsId: Id
    replicas: Count

class ConfigurationVersionServiceOverridesItemPublicRoutesItem(Model):
    domain: str
    path: str
    targetPort: Count
    tls: bool

class DeploymentPlanChangesItemTarget(Model):
    type: str
    id: Id

class DeploymentPlanChangesItemBefore(Model):
    replicas: Count
    releaseId: Id

class DeploymentPlanChangesItemAfter(Model):
    replicas: Count
    releaseId: Id

class DeploymentPlanChecksItem(Model):
    code: str
    status: str
    message: str

class DeploymentPlanWarningsItem(Model):
    code: str
    message: str

class DeploymentPlacementSnapshotItem(Model):
    serviceId: Id
    vpsId: Id
    replicas: Count

class DeploymentResult(Model):
    updatedInstanceIds: list[Id]
    failedInstanceIds: list[str]
    mixedReleases: bool

class InstanceRuntime(Model):
    kind: str
    projectName: str
    containerId: Id
    containerName: str

class InstanceImage(Model):
    reference: str
    digest: str
    architecture: str

class InstanceHealthcheck(Model):
    status: str
    checkedAt: AwareDatetime
    message: str | None

class InstanceNetworkPortsItem(Model):
    containerPort: Count
    hostPort: Count
    protocol: str

class InstanceMetrics(Model):
    observedAt: AwareDatetime | None
    windowSeconds: Count
    availability: str
    requestsPerSecond: float
    latencyP95Ms: float
    errorRate: Ratio
    cpuRatio: Ratio
    memoryUsedBytes: Count
    memoryLimitBytes: Count
    missingMetrics: list[MissingMetric]

class InstanceObservation(Model):
    observedAt: AwareDatetime | None
    freshness: Literal['fresh', 'stale', 'unknown']
    staleAfterSeconds: Count
    source: str

class ReleaseServiceSpecsItemImage(Model):
    reference: str
    digest: str
    platforms: list[str]

class ReleaseServiceSpecsItemPortsItem(Model):
    port: Count
    protocol: str

class ReleaseServiceSpecsItemResources(Model):
    cpuLimitCores: float
    memoryLimitBytes: Count

class ReleaseServiceSpecsItemHealthcheck(Model):
    path: str
    port: Count
    intervalSeconds: Count
    timeoutSeconds: Count
    retries: Count

class ReleaseMigrationsItem(Model):
    name: str
    artifactId: Id
    requiresCompatibilityCheck: bool

class Repository(Model):
    id: Id
    applicationId: Id
    integrationId: Id
    provider: str
    name: str
    cloneUrl: str
    webUrl: str
    defaultBranch: str
    selectedRef: str
    manifestPath: str
    status: str
    lastSyncedAt: AwareDatetime
    revision: Count
    allowedActions: list[str]

class SourceSnapshotRepositoriesItem(Model):
    repositoryId: Id
    commitSha: str
    ref: str
    path: str
    commitMessage: str
    committedAt: AwareDatetime

class Build(Model):
    id: Id
    applicationId: Id
    number: Count
    sourceSnapshotId: Id
    operationId: Id
    status: OperationStatus
    toolchain: BuildToolchain
    runnerVpsId: Id
    checks: list[BuildChecksItem]
    artifactIds: list[Id]
    releaseId: Id
    requestedByUserId: Id
    queuedAt: AwareDatetime
    startedAt: AwareDatetime | None
    finishedAt: AwareDatetime | None
    durationMs: Count | None
    error: Error | None
    allowedActions: list[str]

class Artifact(Model):
    id: Id
    buildId: Id
    kind: str
    name: str
    mediaType: str
    sizeBytes: Count
    digest: str
    location: ArtifactLocation
    createdAt: AwareDatetime
    expiresAt: AwareDatetime | None
    downloadAvailable: bool

class ConfigurationVersionServiceOverridesItem(Model):
    serviceId: Id
    variables: dict[str, str]
    replicas: Count
    placement: list[ConfigurationVersionServiceOverridesItemPlacementItem]
    publicRoutes: list[ConfigurationVersionServiceOverridesItemPublicRoutesItem]

class DeploymentPlanChangesItem(Model):
    action: str
    target: DeploymentPlanChangesItemTarget
    vpsId: Id
    before: DeploymentPlanChangesItemBefore
    after: DeploymentPlanChangesItemAfter

class Deployment(Model):
    id: Id
    number: Count
    applicationId: Id
    environmentId: Id
    releaseId: Id
    previousReleaseIds: list[Id]
    configurationVersionId: Id | None
    planId: Id
    operationId: Id
    status: OperationStatus
    trigger: str
    requestedByUserId: Id
    rollbackOfDeploymentId: str | None
    placementSnapshot: list[DeploymentPlacementSnapshotItem]
    result: DeploymentResult
    queuedAt: AwareDatetime
    startedAt: AwareDatetime | None
    finishedAt: AwareDatetime | None
    durationMs: Count | None
    error: Error | None
    allowedActions: list[str]

class InstanceNetwork(Model):
    privateIp: str
    ports: list[InstanceNetworkPortsItem]

class ReleaseServiceSpecsItem(Model):
    serviceId: Id
    image: ReleaseServiceSpecsItemImage
    command: list[str]
    workingDirectory: str
    ports: list[ReleaseServiceSpecsItemPortsItem]
    resources: ReleaseServiceSpecsItemResources
    healthcheck: ReleaseServiceSpecsItemHealthcheck
    restartPolicy: str
    environmentDefaults: dict[str, str]
    requiredResourceKeys: list[str]
    requiredSecretKeys: list[str]

class SourceSnapshot(Model):
    id: Id
    applicationId: Id
    repositories: list[SourceSnapshotRepositoriesItem]
    createdAt: AwareDatetime

class ConfigurationVersion(Model):
    id: Id
    environmentId: Id
    number: Count
    previousId: Id | None
    variables: dict[str, str]
    serviceOverrides: list[ConfigurationVersionServiceOverridesItem]
    resourceBindingIds: list[Id]
    secretBindingIds: list[Id]
    createdAt: AwareDatetime
    createdByUserId: Id
    changeReason: str

class DeploymentPlan(Model):
    id: Id
    environmentId: Id
    releaseId: Id
    configurationVersionId: Id | None
    baseEnvironmentRevision: Count
    status: str
    changes: list[DeploymentPlanChangesItem]
    checks: list[DeploymentPlanChecksItem]
    warnings: list[DeploymentPlanWarningsItem]
    requiresConfirmation: bool
    createdAt: AwareDatetime
    expiresAt: AwareDatetime
    allowedActions: list[str]

class Instance(Model):
    id: Id
    applicationId: Id
    environmentId: Id
    serviceId: Id
    vpsId: Id
    releaseId: Id
    deploymentId: Id
    configurationVersionId: Id
    name: str
    runtime: InstanceRuntime | None
    image: InstanceImage
    desiredState: Literal['running', 'stopped']
    actualState: Literal['pending', 'starting', 'running', 'stopped', 'failed', 'unknown']
    healthcheck: InstanceHealthcheck
    network: InstanceNetwork
    startedAt: AwareDatetime
    finishedAt: AwareDatetime | None
    restartCount: Count
    exitCode: int | None
    failureReason: str | None
    metrics: InstanceMetrics
    observation: InstanceObservation
    allowedActions: list[str]

class Release(Model):
    id: Id
    applicationId: Id
    version: str
    buildId: Id
    sourceSnapshotId: Id
    serviceSpecs: list[ReleaseServiceSpecsItem]
    migrations: list[ReleaseMigrationsItem]
    notes: str
    createdAt: AwareDatetime
    createdByUserId: Id
    allowedActions: list[str]
