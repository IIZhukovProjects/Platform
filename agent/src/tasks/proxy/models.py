"""Wire contract for public edge tasks, separate from private ingress routes."""

import re
from ipaddress import IPv4Address, ip_network
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Endpoint(Input):
    ip: str
    port: int = Field(ge=1, le=65535)
    weight: int = Field(ge=1, le=100)
    backup: bool = Field(default=False, strict=True)


class Backend(Input):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    algorithm: Literal["round_robin", "least_conn"]
    endpoints: list[Endpoint] = Field(max_length=256)

    @model_validator(mode="after")
    def primary(self):
        if any(e.backup for e in self.endpoints) and not any(
            not e.backup for e in self.endpoints
        ):
            raise ValueError("A backup pool requires a primary endpoint")
        return self


class Route(Input):
    hostname: str
    pathPrefix: str
    backendPoolId: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    tls: Literal["disabled", "automatic"]
    stripPrefix: bool = False
    retryNonIdempotent: bool = False
    maxBodyBytes: int | None = Field(default=None, ge=1, le=64 * 1024**2, strict=True)
    upstreamTimeoutSeconds: int | None = Field(default=None, ge=1, le=300, strict=True)
    allowedMethods: (
        list[Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]] | None
    ) = Field(default=None, min_length=1, max_length=7)

    @model_validator(mode="after")
    def route_options(self):
        if self.stripPrefix and not self.pathPrefix.endswith("/"):
            raise ValueError("Prefix stripping requires a trailing slash")
        if self.allowedMethods is not None and len(set(self.allowedMethods)) != len(
            self.allowedMethods
        ):
            raise ValueError("Allowed methods must be unique")
        return self

    @field_validator("hostname")
    @classmethod
    def hostname_valid(cls, value):
        if (
            len(value) > 253
            or "." not in value
            or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", p)
                for p in value.split(".")
            )
        ):
            raise ValueError("Invalid hostname")
        return value

    @model_validator(mode="after")
    def no_ip_certificate(self):
        try:
            IPv4Address(self.hostname)
        except ValueError:
            return self
        if self.tls != "disabled":
            raise ValueError("IP ingress requires TLS disabled")
        return self

    @field_validator("pathPrefix")
    @classmethod
    def path_valid(cls, value):
        if (
            not re.fullmatch(r"/[A-Za-z0-9_~./-]*", value)
            or ".." in value
            or "//" in value
            or value.startswith("/.well-known/acme-challenge")
        ):
            raise ValueError("Invalid path")
        return value


class Certificate(Input):
    fullchain: str = Field(max_length=65536, repr=False)
    privateKey: str = Field(max_length=65536, repr=False)


class UnavailablePage(Input):
    title: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
    ] = "Приложение временно недоступно"
    message: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
    ] = "Я уже работаю над этим. Попробуйте зайти чуть позже."


class Configuration(Input):
    poolId: str = Field(pattern=r"^edge_[a-f0-9]{32}$")
    revision: int = Field(ge=1)
    enabled: bool = True
    bindAddress: str
    httpPort: int = Field(default=80, ge=1, le=65535)
    meshAddress: str
    challengeLeader: str
    backends: list[Backend] = Field(default_factory=list, max_length=256)
    routes: list[Route] = Field(default_factory=list, max_length=512)
    unavailablePage: UnavailablePage = Field(default_factory=UnavailablePage)
    certificates: dict[str, Certificate] = Field(default_factory=dict, max_length=512)

    def validate_network(self, network):
        mesh = ip_network(network)
        for value in [
            self.meshAddress,
            self.challengeLeader,
            *[e.ip for b in self.backends for e in b.endpoints],
        ]:
            address = IPv4Address(value)
            if address not in mesh or address in (
                mesh.network_address,
                mesh.broadcast_address,
            ):
                raise ValueError("Endpoint is outside WireGuard")
        public = IPv4Address(self.bindAddress)
        if (
            public in mesh
            or public.is_unspecified
            or public.is_multicast
            or public.is_loopback
            or public.is_link_local
        ):
            raise ValueError("Invalid public interface address")
        ids = {b.id for b in self.backends}
        if len(ids) != len(self.backends):
            raise ValueError("Duplicate upstream id")
        seen = set()
        tls = {}
        for route in self.routes:
            if route.backendPoolId not in ids:
                raise ValueError("Unknown upstream")
            key = (route.hostname, route.pathPrefix)
            if key in seen:
                raise ValueError("Conflicting route")
            seen.add(key)
            if route.hostname in tls and tls[route.hostname] != route.tls:
                raise ValueError("Conflicting TLS policy")
            tls[route.hostname] = route.tls
        for name in self.certificates:
            Route.hostname_valid(name)
            if name not in tls or tls[name] != "automatic":
                raise ValueError("Certificate is not used by a TLS route")
        if any(
            e.port in {22, 53, 1111, 18880} for b in self.backends for e in b.endpoints
        ):
            raise ValueError("Reserved upstream port")
        return self
