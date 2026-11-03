"""HTTP input models."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class PostDeploymentPlansInput(Model):
    environmentId: Id
    releaseId: Id
    configurationVersionId: Id
    expectedEnvironmentRevision: Count

class PostDeploymentsInput(Model):
    planId: Id
    confirmed: Literal[True]

class PostDeploymentsIdRollbackPlansInput(Model):
    targetReleaseId: Id
    configurationVersionId: Id
    expectedEnvironmentRevision: Count

class PostArtifactsIdDownloadInput(Model):
    pass

class PostBuildsInputRepositoriesItem(Model):
    repositoryId: Id
    commitSha: str

class PostBuildsInput(Model):
    applicationId: Id
    repositories: list[PostBuildsInputRepositoriesItem]
    toolchainLockRef: str

class PostBuildsIdRetryInput(Model):
    pass

class PostBuildsIdReleasesInput(Model):
    version: str
    notes: str

class PostRepositoriesInput(Model):
    applicationId: Id
    integrationId: Id
    externalRepositoryId: Id
    selectedRef: str
    manifestPath: str

class PostRepositoriesIdSyncInput(Model):
    commitSha: str | None = None

class PostInstancesIdRestartInput(Model):
    reason: str
