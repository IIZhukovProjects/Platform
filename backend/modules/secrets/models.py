"""secrets domain models; no HTTP or mock dependencies."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class SecretRotation(Model):
    status: str
    lastRotatedAt: AwareDatetime
    nextDueAt: AwareDatetime
    operationId: Id
    restartRequired: bool

class SecretBinding(Model):
    id: Id
    secretId: Id
    secretKey: str
    applicationId: Id
    environmentId: Id
    serviceId: Id
    variableName: str
    delivery: Literal['env', 'file', 'sdk']
    versionPolicy: Literal['current-at-deployment', 'pinned']
    status: str
    createdAt: AwareDatetime
    revision: Count
    allowedActions: list[str]

class CredentialMetadata(Model):
    id: Id
    kind: str
    name: str
    projectId: str | None
    storageIntegrationId: Id
    status: str
    publicKeyFingerprint: str
    lastRotatedAt: AwareDatetime
    createdAt: AwareDatetime
    revision: Count
    allowedActions: list[str]

class Secret(Model):
    id: Id
    projectId: Id
    name: str
    description: str
    storageIntegrationId: Id
    keyNames: list[str]
    currentVersion: str
    status: str
    bindingIds: list[Id]
    rotation: SecretRotation
    createdAt: AwareDatetime
    updatedAt: AwareDatetime
    revision: Count
    allowedActions: list[str]

from .catalog import Availability as Availability, ManagedSecret as ManagedSecret, SecretVersion as SecretVersion, SecretAudit as SecretAudit
