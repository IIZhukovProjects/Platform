"""identity domain models; no HTTP or mock dependencies."""

from __future__ import annotations
from typing import Annotated, Literal
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SecretStr,
    model_validator,
)
from platform_backend.common.models import (
    Count,
    Error,
    Health,
    Id,
    MissingMetric,
    Model,
    OperationStatus,
    Ratio,
)


class SessionStepUp(Model):
    verifiedUntil: AwareDatetime | None


class Passkey(Model):
    id: Id
    userId: Id
    name: str
    createdAt: AwareDatetime
    lastUsedAt: AwareDatetime
    backupEligible: bool
    backedUp: bool
    transports: list[str]
    allowedActions: list[str]


class User(Model):
    id: Id
    name: str
    email: str | None
    login: str | None = None
    telegram: dict[str, str | None] | None = None
    emailVerified: bool = False
    avatarUrl: str | None
    status: Literal["invited", "active", "disabled"]
    platformRole: str
    membershipIds: list[Id]
    lastSeenAt: AwareDatetime | None
    createdAt: AwareDatetime
    revision: Count
    allowedActions: list[str]


class MembershipScope(Model):
    type: str
    projectId: str | None


class Role(Model):
    id: Id
    key: str
    name: str
    description: str
    scopeTypes: list[str]
    permissions: list[str]
    builtIn: bool


class Session(Model):
    id: Id
    userId: Id
    expiresAt: AwareDatetime
    lastAuthenticatedAt: AwareDatetime
    membershipIds: list[Id]
    permissions: list[str]
    csrfToken: str
    authenticationMethods: list[str]
    stepUp: SessionStepUp
    locale: str
    timezone: str


class Membership(Model):
    id: Id
    userId: Id
    roleId: Id
    scope: MembershipScope
    status: str
    createdAt: AwareDatetime
    revision: Count
