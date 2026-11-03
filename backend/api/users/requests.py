"""HTTP input models."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class PostUsersInputMembershipsItemScope(Model):
    type: str
    projectId: Id

class PostUsersInputMembershipsItem(Model):
    roleId: Id
    scope: PostUsersInputMembershipsItemScope

class PostUsersInput(Model):
    name: str
    email: str
    memberships: list[PostUsersInputMembershipsItem]
    sendInvitation: Literal[False]

class PostUsersIdInvitationsInput(Model):
    delivery: Literal['email']

class PatchUsersIdInput(Model):
    name: str | None = None
    status: str | None = None

class PostMembershipsInput(Model):
    userId: Id
    roleId: Id
    scope: str

class PatchMembershipsIdInput(Model):
    roleId: Id
    scope: str

class DeleteMembershipsIdInput(Model):
    pass
