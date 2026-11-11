from typing import Literal
from pydantic import Field, model_validator
from platform_backend.common.models import Model


class Scope(Model):
    type: Literal["platform", "project"]
    projectId: str | None = Field(default=None, pattern="^[a-zA-Z0-9_-]{1,100}$")

    @model_validator(mode="after")
    def valid_scope(self):
        if (self.type == "project") != bool(self.projectId):
            raise ValueError("Only project scopes require projectId")
        return self


class Grant(Model):
    roleId: str = Field(min_length=1, max_length=100)
    scope: Scope


class Invitation(Model):
    email: str | None = Field(default=None, max_length=254)
    userId: str | None = Field(default=None, max_length=100)
    memberships: list[Grant] = Field(default_factory=list, max_length=64)
    delivery: Literal["link", "email"] = "link"
    purpose: Literal["enroll", "reset"] = "enroll"


class CreateUser(Model):
    email: str = Field(min_length=3, max_length=254)
    name: str = Field(default="", max_length=100)


class UpdateUser(Model):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    status: Literal["active", "disabled"] | None = None


class RoleInput(Model):
    key: str = Field(pattern="^[a-z][a-z0-9_.-]{0,99}$")
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=1000)
    permissions: list[str] = Field(min_length=1, max_length=100)
    scopeTypes: list[Literal["platform", "project"]] = Field(min_length=1, max_length=2)


class MembershipInput(Grant):
    userId: str = Field(min_length=1, max_length=100)
