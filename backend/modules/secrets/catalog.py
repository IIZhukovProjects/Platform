"""Secret metadata, availability rules, versions and audit; never plaintext values."""

from typing import Annotated, Literal
from pydantic import Field, model_validator
from platform_backend.common.models import Model, Id
from pydantic import AwareDatetime

Name = Annotated[str, Field(min_length=1, max_length=128)]


class Availability(Model):
    projectId: Id
    applicationId: Id | None = None
    environmentId: Id | None = None
    serviceId: Id | None = None
    runtime: bool = False

    @model_validator(mode="after")
    def application_required(self):
        if (self.environmentId or self.serviceId) and not self.applicationId:
            raise ValueError("Environment and service require applicationId")
        if self.runtime and not (self.environmentId and self.serviceId):
            raise ValueError("Runtime reads require a specific environment and service")
        return self


class ManagedSecret(Model):
    id: Id
    name: Name
    description: str = ""
    bindings: list[Availability] = Field(default_factory=list)
    currentVersion: int
    status: Literal["active", "archived"] = "active"
    revision: int
    createdAt: AwareDatetime
    updatedAt: AwareDatetime
    createdBy: str


class SecretVersion(Model):
    version: int
    keyId: str
    createdAt: AwareDatetime
    createdBy: str


class SecretAudit(Model):
    id: Id
    secretId: Id
    actorId: str
    action: str
    version: int
    createdAt: AwareDatetime
