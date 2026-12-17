"""HTTP input models."""

from __future__ import annotations
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from platform_backend.common.models import Count, Id, Model
from agent.src.modules.configuration import Packages, Ingress
from platform_backend.modules.vps.models import AGENT_VERSION, VpsRegion


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SSH(Input):
    host: str
    port: int = Field(default=22, ge=1, le=65535)
    username: str = "root"
    password: SecretStr | None = None
    privateKey: SecretStr | None = None
    expectedFingerprint: str | None = None


class AddHost(Input):
    name: str = Field(pattern="^[a-z][a-z0-9-]{0,48}$")
    ssh: SSH
    labels: dict[str, str] = Field(default_factory=dict, max_length=64)
    region: VpsRegion | None = None
    enrollmentMode: Literal["automatic","ssh-script"] = "automatic"


class Command(Input):
    argv: list[str] = Field(min_length=1, max_length=128)
    cwd: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    timeoutSeconds: int = Field(default=60, ge=1, le=3600)
    maxOutputBytes: int = Field(default=65536, ge=1024, le=1048576)


class NetworkRecord(Input):
    name: str = Field(
        max_length=253,
        pattern="^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\\.)+apps\\.platform\\.internal$",
    )
    ip: str


class ServiceAction(Input):
    action: Literal["start", "stop", "restart", "status"]
    timeoutSeconds: int = Field(default=120, ge=1, le=3600)


class Empty(Input):
    pass


class AgentAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="", max_length=500)
    version: Literal[
        "0.2.0",
        "0.2.1",
        "0.2.2",
        "0.2.3",
        "0.2.4",
        "0.2.5",
        "0.2.6",
        "0.2.7",
        "0.2.8",
        "0.2.9",
        "0.2.10",
    ] = Field(default=AGENT_VERSION, validate_default=True)


class AgentUpgrade(AgentAction):
    mode: Literal["software-only"] | None = None
    sourceSha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def software_source_is_pinned(self):
        if self.mode == "software-only":
            if self.version != AGENT_VERSION or self.sourceSha256 is None:
                raise ValueError("Software-only upgrade requires the pinned version and archive SHA-256")
        elif self.sourceSha256 is not None:
            raise ValueError("Source SHA-256 requires software-only mode")
        return self


class HostSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    packages: Packages = Field(default_factory=lambda: Packages(nginx=True))
    ingress: Ingress = Field(default_factory=lambda: Ingress(enabled=True))
    terminalEnabled: bool = True


class ConnectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConnectionConfirmation(ConnectionInput):
    challengeId: str
    fingerprint: str


class ConnectionUpdate(ConnectionInput):
    host: str | None = None
    port: int | None = None
    username: str | None = None
    password: SecretStr | None = None
    privateKey: SecretStr | None = None


class TerminalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vpsId: str
    columns: int = Field(default=80, ge=1, le=500)
    rows: int = Field(default=24, ge=1, le=500)


class HostInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HostPatch(HostInput):
    name: str | None = Field(default=None, pattern="^[a-z][a-z0-9-]{0,48}$")
    labels: dict[str, str] | None = None
    maintenance: bool | None = None
    schedulingEnabled: bool | None = None


class HostEmpty(HostInput):
    pass


class HostCancel(HostInput):
    reason: str = Field(default="", max_length=1000)


class HostDetach(HostInput):
    planId: str
    instanceDisposition: Literal["retain"]
    confirmName: str


class ProjectBindings(Model):
    projectIds: list[Annotated[str, Field(pattern="^[a-zA-Z0-9_-]{1,100}$")]] = Field(
        max_length=100
    )
