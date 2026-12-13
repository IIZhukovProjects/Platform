"""Project catalog, independent of deployment and infrastructure state."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from platform_backend.common.models import Count, Id, Model

Name = Annotated[str, Field(min_length=1, max_length=256)]


class CatalogEntity(Model):
    id: Id
    name: Name
    createdAt: AwareDatetime
    updatedAt: AwareDatetime
    revision: Count


class Project(CatalogEntity):
    slug: Name
    description: str = ""
    labels: dict[str, str] = Field(default_factory=dict)


class Repository(Model):
    id: Id
    # Open provider identifier: adapters can add providers without changing this model.
    provider: Name
    url: Annotated[str, Field(min_length=1, max_length=2048)]
    ref: Name | None = None
    revision: Count = 1
    lastCommit: str | None = None
    lastSyncedAt: AwareDatetime | None = None
    lastCheckedAt: AwareDatetime | None = None
    syncStatus: Literal["never", "queued", "running", "succeeded", "failed"] = "never"
    syncError: str | None = None
    warnings: list[str] = Field(default_factory=list)


class Application(CatalogEntity):
    projectId: Id
    repositoryId: Id
    slug: Name
    description: str = ""
    labels: dict[str, str] = Field(default_factory=dict)


class Environment(CatalogEntity):
    applicationId: Id
    kind: Literal["test", "prod"]


class Service(CatalogEntity):
    applicationId: Id
    key: Name
    description: str = ""
    source: Literal["manifest", "manual"]
    discoveryStatus: Literal["present", "missing"] = "present"
    definition: dict[str, JsonValue] = Field(default_factory=dict)
    sourcePath: str | None = None
    manifestPath: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_manifest_origin(self):
        if self.source == "manifest" and not self.manifestPath:
            raise ValueError("Manifest services require manifestPath")
        if self.source == "manual" and self.manifestPath is not None:
            raise ValueError("Manual services cannot have manifestPath")
        return self


class ServiceDetail(Service):
    canDelete: bool


class DiscoveredService(Model):
    key: Name
    name: Name
    description: str = ""
    sourcePath: str
    manifestPath: str
    definition: dict[str, JsonValue]


class SyncJob(Model):
    id: Id
    repositoryId: Id
    status: Literal["queued", "running", "succeeded", "failed", "superseded"]
    force: bool
    requestedAt: AwareDatetime
    finishedAt: AwareDatetime | None = None
    commit: str | None = None
    changed: bool = False
    error: str | None = None
    warnings: list[str] = Field(default_factory=list)


from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Snapshot:
    commit: str
    files: dict[str, bytes]


class RepositoryProvider(Protocol):
    def head(self, repository: Repository) -> str: ...
    def snapshot(
        self, repository: Repository, commit: str, filenames: set[str]
    ) -> Snapshot: ...
