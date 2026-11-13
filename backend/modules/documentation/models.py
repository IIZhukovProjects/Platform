"""Documentation source configuration, immutable builds and navigation."""

from typing import Annotated, Literal, Protocol

from platform_backend.common.models import Model
from pydantic import Field, field_validator


def relative_path(value):
    if (
        not value
        or len(value) > 512
        or value.startswith("/")
        or any(p in ("", ".", "..") for p in value.split("/"))
        or any(c in value for c in "\\?#%*[]{}\x00\r\n")
    ):
        raise ValueError("Expected a relative repository path without traversal")
    return value


class SourceInput(Model):
    repositoryId: Annotated[str, Field(min_length=1, max_length=200)]
    path: str = "docs"
    manifest: str = "docs.yaml"

    @field_validator("path", "manifest")
    @classmethod
    def safe_path(cls, value):
        return relative_path(value)

    @field_validator("manifest")
    @classmethod
    def yaml_manifest(cls, value):
        if "/" in value or not value.endswith((".yaml", ".yml")):
            raise ValueError(
                "Manifest must be a YAML filename in the documentation root"
            )
        return value


class Source(SourceInput):
    id: str
    projectId: str
    applicationId: str
    repositoryName: str
    githubRepositoryId: str
    revision: int
    branch: Literal["main"] = "main"
    lastCheckedCommit: str | None = None
    lastCheckedRevision: int | None = None
    latestBuildId: str | None = None
    requestedBuildId: str | None = None


class Page(Model):
    id: str
    name: str
    path: str | None = None
    children: list["Page"] = Field(default_factory=list)


class Build(Model):
    id: str
    sourceId: str
    configRevision: int
    requestedBy: str
    requestedCommit: str | None = None
    commit: str | None = None
    digest: str | None = None
    status: Literal[
        "queued", "running", "published", "unchanged", "failed", "superseded"
    ]
    createdAt: float
    finishedAt: float | None = None
    error: str | None = None
    navigation: list[Page] = Field(default_factory=list)
    objects: dict[str, str] = Field(default_factory=dict)


class ObjectStore(Protocol):
    def put(self, key: str, content: bytes, content_type: str): ...
    def get(self, key: str) -> bytes: ...


ASSET_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


class DocumentationProvider(Protocol):
    def repository_id(self, repository) -> str: ...
    def head(self, repository) -> str: ...
    def directory(self, repository, commit: str, root: str) -> dict[str, bytes]: ...
