"""HTTP input models."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class DeleteSessionInput(Model):
    pass

class PostAuthPasskeysLoginOptionsInput(Model):
    email: str | None = None

class PostAuthPasskeysLoginVerifyInput(Model):
    challengeId: Id
    credential: dict[str, JsonValue]

class PostAuthPasskeysRegistrationOptionsInput(Model):
    name: str

class PostAuthPasskeysRegistrationVerifyInput(Model):
    challengeId: Id
    name: str
    credential: dict[str, JsonValue]

class DeleteAuthPasskeysIdInput(Model):
    pass

class PostAuthStepUpOptionsInputTarget(Model):
    type: Literal['secret']
    id: str

class PostAuthStepUpOptionsInput(Model):
    action: Literal['secret.reveal']
    target: PostAuthStepUpOptionsInputTarget
    keyNames: list[str]

class PostAuthStepUpVerifyInput(Model):
    challengeId: Id
    credential: dict[str, JsonValue]

class PostAuthEnrollmentExchangeInput(Model):
    oneTimeToken: str

class PostAuthRecoveryStartInput(Model):
    email: str

class PostAuthRecoveryVerifyInput(Model):
    oneTimeToken: str

class PostAuthGithubConnectInput(Model):
    returnPath: str
