"""projects domain models; no HTTP or mock dependencies."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class Application(Model):
    id: Id
    projectId: Id
    name: str
    slug: str
    description: str
    iconKey: str
    repositoryIds: list[Id]
    environmentIds: list[Id]
    serviceIds: list[Id]
    defaultEnvironmentId: Id
    health: Health
    activeAlertCount: Count
    lastDeploymentId: Id | None
    labels: dict[str, str]
    createdAt: AwareDatetime
    updatedAt: AwareDatetime
    revision: Count
    allowedActions: list[str]

class EnvironmentServiceStatesItemPlacementItem(Model):
    vpsId: Id
    replicas: Count

class EnvironmentServiceStatesItemMetrics(Model):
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

class EnvironmentServiceStatesItemObservation(Model):
    observedAt: AwareDatetime
    freshness: Literal['fresh', 'stale', 'unknown']
    staleAfterSeconds: Count
    source: str

class EnvironmentMetrics(Model):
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

class EnvironmentObservation(Model):
    observedAt: AwareDatetime
    freshness: Literal['fresh', 'stale', 'unknown']
    staleAfterSeconds: Count
    source: str

class Project(Model):
    id: Id
    name: str
    slug: str
    description: str
    applicationIds: list[Id]
    labels: dict[str, str]
    createdAt: AwareDatetime
    updatedAt: AwareDatetime
    revision: Count
    allowedActions: list[str]

class Service(Model):
    id: Id
    applicationId: Id
    key: str
    name: str
    description: str
    kind: str
    repositoryId: Id
    sourcePath: str
    dependsOnServiceIds: list[str]
    protocols: list[str]
    labels: dict[str, str]
    createdAt: AwareDatetime
    updatedAt: AwareDatetime
    revision: Count
    allowedActions: list[str]

class EnvironmentServiceStatesItem(Model):
    serviceId: Id
    health: Health
    desiredReplicas: Count
    readyReplicas: Count
    runningReplicas: Count
    failedReplicas: Count
    desiredReleaseId: Id | None
    observedReleaseIds: list[Id]
    placement: list[EnvironmentServiceStatesItemPlacementItem]
    metrics: EnvironmentServiceStatesItemMetrics
    observation: EnvironmentServiceStatesItemObservation

class Environment(Model):
    id: Id
    applicationId: Id
    name: str
    slug: str
    kind: str
    health: Health
    desiredReleaseId: Id | None
    appliedReleaseIds: list[Id]
    configurationVersionId: Id | None
    lastSuccessfulDeploymentId: Id | None
    lastDeploymentId: Id | None
    activeDeploymentId: str | None
    serviceStates: list[EnvironmentServiceStatesItem]
    resourceBindingIds: list[Id]
    secretBindingIds: list[Id]
    publicUrls: list[str]
    metrics: EnvironmentMetrics
    observation: EnvironmentObservation
    createdAt: AwareDatetime
    updatedAt: AwareDatetime
    revision: Count
    allowedActions: list[str]
