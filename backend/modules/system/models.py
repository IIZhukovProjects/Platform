"""system domain models; no HTTP or mock dependencies."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class IntegrationConfig(Model):
    organization: str
    installationId: Id

class RegistryConfig(Model):
    endpoint: str
    namespace: str
    credentialRef: str

class VaultConfig(Model):
    endpoint: str
    namespace: str | None
    mount: str
    credentialRef: str

class ObservabilityConfig(Model):
    grafanaUrl: str
    metricsDatasourceUid: str
    logsDatasourceUid: str
    tracesDatasourceUid: str | None
    credentialRef: str

class VpsProviderConfig(Model):
    provider: str
    accountLabel: str

class OperationTarget(Model):
    type: str
    id: Id

class OperationProgress(Model):
    completedSteps: Count
    totalSteps: Count
    currentStepId: str | None

class OperationStepsItem(Model):
    id: Id
    key: str
    name: str
    status: str
    attempt: Count
    startedAt: AwareDatetime | None
    finishedAt: AwareDatetime | None
    durationMs: Count | None
    error: Error | None

class OperationCancellation(Model):
    requestedAt: AwareDatetime | None
    safePointAvailable: bool

class OperationResult(Model):
    deploymentId: Id

class OverviewScope(Model):
    projectId: str | None
    applicationId: str | None
    environmentId: str | None

class OverviewCounts(Model):
    applications: Count
    environments: Count
    healthyEnvironments: Count
    reachableVps: Count
    totalVps: Count
    activeAlerts: Count
    activeOperations: Count
    deployments24h: Count
    failedDeployments24h: Count
    expectedBackups: Count
    successfulBackups: Count

class OverviewMetrics(Model):
    observedAt: AwareDatetime
    windowSeconds: Count
    availability: str
    requestsPerSecond: float
    latencyP95Ms: float
    errorRate: Ratio
    cpuRatio: Ratio
    memoryUsedBytes: Count
    memoryLimitBytes: Count
    missingMetrics: list[MissingMetric]

class PlatformSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    locale: str = 'ru'
    timezone: str = 'Europe/Moscow'

class Integration(Model):
    id: Id
    kind: Literal['github', 'registry', 'vault', 'observability', 'vps-provider']
    name: str
    status: str
    displayTarget: str
    config: IntegrationConfig | RegistryConfig | VaultConfig | ObservabilityConfig | VpsProviderConfig
    capabilities: list[str]
    lastCheckedAt: AwareDatetime
    lastSuccessfulAt: AwareDatetime
    error: Error | None
    revision: Count
    allowedActions: list[str]

    @model_validator(mode='after')
    def match_provider(self):
        expected = {'github': IntegrationConfig, 'registry': RegistryConfig, 'vault': VaultConfig, 'observability': ObservabilityConfig, 'vps-provider': VpsProviderConfig}[self.kind]
        if not isinstance(self.config, expected):
            raise ValueError('Integration kind and config must match')
        return self

class Operation(Model):
    id: Id
    kind: str
    target: OperationTarget
    projectId: Id | None
    applicationId: Id | None
    environmentId: Id | None
    status: OperationStatus
    requestedByUserId: Id | None
    progress: OperationProgress
    steps: list[OperationStepsItem]
    attempt: Count
    maxAttempts: Count
    nextAttemptAt: AwareDatetime | None
    parentOperationId: str | None
    retryOfOperationId: str | None
    cancellation: OperationCancellation
    queuedAt: AwareDatetime
    startedAt: AwareDatetime | None
    finishedAt: AwareDatetime | None
    durationMs: Count | None
    error: Error | None
    result: dict[str, JsonValue]
    revision: Count
    allowedActions: list[str]

class Overview(Model):
    id: Id
    scope: OverviewScope
    counts: OverviewCounts
    lastSuccessfulBackupAt: AwareDatetime
    problemEnvironmentIds: list[Id]
    recentDeploymentIds: list[Id]
    activeOperationIds: list[Id]
    recentNotificationIds: list[Id]
    metrics: OverviewMetrics
    observedAt: AwareDatetime
