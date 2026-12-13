"""Versioned configuration for one service, environment and schema."""

from datetime import datetime
from typing import Literal

from platform_backend.common.models import Id, Model
from pydantic import Field, JsonValue


class ConfigTarget(Model):
    id: Id
    projectId: Id
    applicationId: Id
    environmentId: Id
    serviceId: Id
    schemaVersion: str
    schema_: dict[str, JsonValue] = Field(serialization_alias="schema")


class ConfigSnapshot(Model):
    schemaVersion: str
    revision: int
    values: dict[str, JsonValue]


class ConfigRevision(ConfigSnapshot):
    createdAt: datetime
    createdBy: str
    restoredFrom: int | None = None


class ConfigUsage(Model):
    status: Literal["active", "unused"]
    canDelete: bool
    revision: int


class ConfigDetail(ConfigTarget, ConfigUsage):
    published: ConfigRevision | None


class ConfigSummary(ConfigUsage):
    id: Id
    projectId: Id
    applicationName: str
    environmentName: str
    serviceName: str
    schemaVersion: str


class ConfigCredential(Model):
    id: Id
    createdAt: datetime
    createdBy: str


class IssuedCredential(ConfigCredential):
    token: str
    path: str
