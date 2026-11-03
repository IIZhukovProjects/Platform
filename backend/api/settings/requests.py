"""HTTP input models."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class PostIntegrationsInput(Model):
    kind: str
    name: str
    config: dict[str, JsonValue]
    credentials: dict[str, JsonValue]

class PatchIntegrationsIdInput(Model):
    name: str | None = None
    config: dict[str, JsonValue] | None = None
    credentials: dict[str, JsonValue] | None = None

class PostIntegrationsIdCheckInput(Model):
    pass

class PostIntegrationsIdDisconnectInput(Model):
    reason: str

class PatchSettingsInput(Model):
    locale: str | None = None
    timezone: str | None = None
