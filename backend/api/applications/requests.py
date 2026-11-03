"""HTTP input models."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class PostApplicationsInputInitialenvironment(Model):
    name: str
    slug: str
    kind: str

class PostApplicationsInput(Model):
    projectId: Id
    name: str
    slug: str
    repositoryIds: list[Id]
    initialEnvironment: PostApplicationsInputInitialenvironment

class PatchApplicationsIdInput(Model):
    name: str | None = None
    description: str | None = None
    labels: dict[str, str] | None = None
    defaultEnvironmentId: Id | None = None

class PostApplicationsIdDeletionPlansInput(Model):
    pass

class DeleteApplicationsIdInput(Model):
    planId: Id
    confirmName: str

class PostApplicationsIdEnvironmentsInput(Model):
    name: str
    slug: str
    kind: str

class PostEnvironmentsIdConfigurationVersionsInput(Model):
    baseVersionId: Id
    variables: dict[str, str]
    serviceOverrides: list[dict[str, JsonValue]]
    resourceBindingIds: list[Id]
    secretBindingIds: list[Id]
    changeReason: str
