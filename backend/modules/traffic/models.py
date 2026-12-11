"""Public edge routing; deliberately independent of private service ingress."""

import re
from ipaddress import IPv4Address
from typing import Annotated, Literal

from platform_backend.common.models import Model
from pydantic import Field, StringConstraints, field_validator, model_validator

Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")]
Port = Annotated[int, Field(ge=1, le=65535)]


class ProxyNode(Model):
    vpsId: Key
    bindAddress: str
    httpPort: Port = 80

    @field_validator("bindAddress")
    @classmethod
    def address(cls, value):
        ip = IPv4Address(value)
        if ip.is_unspecified or ip.is_multicast or ip.is_loopback or ip.is_link_local:
            raise ValueError("Use an explicit address of the public-facing interface")
        return str(ip)


class Replica(Model):
    id: Key
    vpsId: Key
    port: Port
    weight: int = Field(default=1, ge=1, le=100)
    state: Literal["ready", "draining", "disabled"] = "ready"
    backup: bool = Field(default=False, strict=True)


class BackendPool(Model):
    id: Key
    projectId: Key
    applicationId: Key
    environmentId: Key
    serviceId: Key
    algorithm: Literal["round_robin", "least_conn"] = "round_robin"
    replicas: list[Replica] = Field(default_factory=list, max_length=256)

    @model_validator(mode="after")
    def unique(self):
        if len({r.id for r in self.replicas}) != len(self.replicas):
            raise ValueError("Replica ids must be unique")
        if len({(r.vpsId, r.port) for r in self.replicas}) != len(self.replicas):
            raise ValueError("Duplicate replica endpoint")
        if any(r.backup for r in self.replicas) and not any(r.state == 'ready' and not r.backup for r in self.replicas):
            raise ValueError("A backup pool requires a ready primary replica")
        return self


class Route(Model):
    id: Key
    hostname: str
    pathPrefix: str = "/"
    backendPoolId: Key
    tls: Literal["disabled", "automatic"] = "automatic"
    stripPrefix: bool = False
    retryNonIdempotent: bool = False
    maxBodyBytes: int | None = Field(default=None, ge=1, le=64 * 1024**2, strict=True)
    upstreamTimeoutSeconds: int | None = Field(default=None, ge=1, le=300, strict=True)
    allowedMethods: list[Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]] | None = Field(default=None, min_length=1, max_length=7,
        description="Optional nginx method allowlist; GET also permits HEAD")

    @model_validator(mode="after")
    def route_options(self):
        if self.stripPrefix and not self.pathPrefix.endswith("/"):
            raise ValueError("Prefix stripping requires a trailing slash")
        if self.allowedMethods is not None and len(set(self.allowedMethods)) != len(self.allowedMethods):
            raise ValueError("Allowed methods must be unique")
        return self

    @field_validator("hostname")
    @classmethod
    def domain(cls, value):
        value = value.rstrip(".").lower().encode("idna").decode("ascii")
        if (
            len(value) > 253
            or "." not in value
            or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", p)
                for p in value.split(".")
            )
        ):
            raise ValueError("Expected an exact FQDN, without wildcard or port")
        try:
            IPv4Address(value)
        except ValueError:
            return value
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
    def path(cls, value):
        if (
            not re.fullmatch(r"/(?:[A-Za-z0-9_~/-]|[.](?![.]))*", value)
            or "//" in value
            or value.startswith("/.well-known/acme-challenge")
        ):
            raise ValueError("Invalid path prefix or reserved ACME path")
        return value


class UnavailablePage(Model):
    title: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
    ]
    message: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
    ]


class PoolSpec(Model):
    name: str = Field(min_length=1, max_length=120)
    acmeEmail: str = Field(min_length=3, max_length=254)
    nodes: list[ProxyNode] = Field(default_factory=list, max_length=32)
    backends: list[BackendPool] = Field(default_factory=list, max_length=256)
    routes: list[Route] = Field(default_factory=list, max_length=512)
    unavailablePage: UnavailablePage | None = None

    @field_validator("acmeEmail")
    @classmethod
    def email(cls, value):
        if not re.fullmatch(r"[^\s@]+@[^\s@]+[.][^\s@]+", value):
            raise ValueError("Invalid ACME contact email")
        return value

    @model_validator(mode="after")
    def consistent(self):
        if not self.nodes and (self.backends or self.routes):
            raise ValueError("A pool without nodes cannot have routes")
        for items in (self.nodes, self.backends, self.routes):
            ids = [getattr(i, "id", getattr(i, "vpsId", None)) for i in items]
            if len(set(ids)) != len(ids):
                raise ValueError("Duplicate identifiers")
        backends = {b.id for b in self.backends}
        routes = set()
        tls = {}
        for route in self.routes:
            if route.backendPoolId not in backends:
                raise ValueError("Unknown backend pool")
            key = (route.hostname, route.pathPrefix)
            if key in routes:
                raise ValueError("Conflicting domain/path routes")
            routes.add(key)
            if route.hostname in tls and tls[route.hostname] != route.tls:
                raise ValueError("Routes of one hostname must use the same TLS policy")
            tls[route.hostname] = route.tls
        return self


class ProxyPool(Model):
    id: Key
    revision: int = Field(ge=1)
    spec: PoolSpec


class NodeDeployment(Model):
    runtimeStatus: str = "unknown"
    checkedAt: float | None = None
    runtimeError: str | None = None
    vpsId: Key
    desiredRevision: int
    appliedRevision: int | None = None
    enabled: bool
    operationId: str
    status: str
    error: str | None = None
    certificates: list[dict] = Field(default_factory=list)


class ProxyHost(Model):
    id: str
    name: str
    meshAddress: str
