"""HTTP input models."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class PostSecretsInputValues(Model):
    key: str

class PostSecretsInput(Model):
    projectId: Id
    name: str
    description: str
    values: PostSecretsInputValues

class PostSecretsIdRotateInput(Model):
    values: dict[str, str]
    reason: str

class PostSecretBindingsInput(Model):
    secretId: Id
    secretKey: str
    environmentId: Id
    serviceId: Id
    variableName: str
    delivery: str

class DeleteSecretBindingsIdInput(Model):
    pass

class PostSecretsIdRevealInput(Model):
    grantId: Id
    keyNames: list[str]

class PostCredentialsInput(Model):
    kind: str
    name: str
    projectId: Id
    storageIntegrationId: Id
    values: dict[str, str]

class PostCredentialsIdRotateInput(Model):
    values: dict[str, str]
    reason: str

class DeleteCredentialsIdInput(Model):
    pass

class PatchSecretBindingsIdInput(Model):
    secretKey: str | None = None
    variableName: str | None = None
    versionPolicy: str | None = None

class PatchSecretsIdInput(Model):
    name: str | None = None
    description: str | None = None

class PostSecretsIdDeletionPlansInput(Model):
    pass

class DeleteSecretsIdInput(Model):
    planId: Id
    confirmName: str
