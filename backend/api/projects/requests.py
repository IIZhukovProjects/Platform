"""HTTP input models."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class PostProjectsInput(Model):
    name: str
    slug: str
    description: str
    labels: dict[str, str]

class PatchProjectsIdInput(Model):
    name: str | None = None
    description: str | None = None
    labels: dict[str, str] | None = None
