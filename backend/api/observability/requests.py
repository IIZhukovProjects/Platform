"""HTTP input models."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class ExploreTarget(Model):
    type: str
    id: Id

class PostObservabilityExploreLinksInput(Model):
    signal: str
    target: ExploreTarget
    fromAt: AwareDatetime
    toAt: AwareDatetime

class PostAlertsIdAcknowledgementsInput(Model):
    comment: str

class PostNotificationsIdReadInput(Model):
    pass

class PostNotificationsReadInput(Model):
    throughCreatedAt: AwareDatetime
    throughId: Id
