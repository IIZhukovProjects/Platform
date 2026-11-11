"""HTTP inputs for the project catalog."""

from typing import Annotated, Literal
from pydantic import Field, JsonValue, StringConstraints, model_validator
from platform_backend.common.models import Model

Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
]
Slug = Annotated[str, StringConstraints(pattern=r"^[\w-]{1,80}$")]


class CreateProject(Model):
    name: Name
    slug: Slug | None = None
    description: str = Field(default="", max_length=10000)
    labels: dict[str, str] = Field(default_factory=dict)


class UpdateProject(Model):
    name: Name | None = None
    slug: Slug | None = None
    description: str | None = Field(default=None, max_length=10000)
    labels: dict[str, str] | None = None


class RepositoryInput(Model):
    provider: Name = "github"
    url: str = Field(min_length=1, max_length=2048)
    ref: Name | None = None


class CreateApplication(Model):
    name: Name
    slug: Slug | None = None
    repository: RepositoryInput
    environments: list[Literal["test", "prod"]] = Field(
        default_factory=lambda: ["prod"], min_length=1, max_length=2
    )

    @model_validator(mode="after")
    def unique_environments(self):
        if len(set(self.environments)) != len(self.environments):
            raise ValueError("Duplicate environments")
        return self


class UpdateApplication(UpdateProject):
    environments: list[Literal["test", "prod"]] | None = Field(
        default=None, min_length=1, max_length=2
    )


class UpdateRepository(Model):
    ref: Name | None = None


class SyncInput(Model):
    force: bool = False


class CreateService(Model):
    key: Name
    name: Name
    description: str = Field(default="", max_length=10000)
    sourcePath: str | None = Field(default=None, max_length=2048)
    labels: dict[str, str] = Field(default_factory=dict)
    definition: dict[str, JsonValue] = Field(default_factory=dict)


class UpdateService(Model):
    key: Name | None = None
    name: Name | None = None
    description: str | None = Field(default=None, max_length=10000)
    sourcePath: str | None = Field(default=None, max_length=2048)
    labels: dict[str, str] | None = None
    definition: dict[str, JsonValue] | None = None
