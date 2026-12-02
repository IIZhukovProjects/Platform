"""Versioned Platform configuration and reports for the independent VPN service."""
import base64
import ipaddress
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator, model_serializer

from .egress_topology import InternetTopology
from .wg_direct_policy import DirectProfile


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Scope(Model):
    projectId: str = Field(min_length=1, max_length=256)
    applicationId: str = Field(min_length=1, max_length=256)
    environmentId: str = Field(min_length=1, max_length=256)
    serviceId: str = Field(min_length=1, max_length=256)

    def matches_workload(self, workload):
        return all(getattr(self, field) == workload.get(key) for field, key in (
            ("projectId", "project_id"), ("applicationId", "application_id"),
            ("environmentId", "environment_id"), ("serviceId", "service_id")))


class ProxyEndpoint(Model):
    vpsId: str = Field(min_length=1)
    url: str
    signingSecretRef: str = Field(min_length=1)
    signingSecretVersion: int = Field(default=1, ge=1)

    @field_validator("url")
    @classmethod
    def origin(cls, value):
        try:
            parsed = urlsplit(value)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.port == 0
                    or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or parsed.path not in ("", "/") or "\\" in value
                    or any(c.isspace() or ord(c) < 32 for c in value)):
                raise ValueError
        except ValueError:
            raise ValueError("Proxy requires a verified HTTPS origin") from None
        return value.rstrip("/")


class WireGuardIngressPublic(Model):
    directProfileId: str | None = None
    vpsId: str = Field(min_length=1)
    endpoint: str
    publicKey: str
    interface: str = Field(default="wg-internet", pattern=r"^wg-[a-z0-9-]{1,11}$")
    serverAddresses: tuple[str, ...] = Field(min_length=2, max_length=2)
    dns: tuple[str, ...] = Field(min_length=1, max_length=4)
    mtu: int = Field(default=1280, ge=1280, le=1420)
    persistentKeepalive: int = Field(default=25, ge=0, le=65535)

    @field_validator("interface")
    @classmethod
    def isolated_interface(cls, value):
        if value in ("wg-access", "wg-platform"):
            raise ValueError("Management WireGuard interfaces cannot be used for internet devices")
        return value

    @field_validator("endpoint")
    @classmethod
    def wg_endpoint(cls, value):
        try:
            parsed = urlsplit("//" + value)
            if (not parsed.hostname or not parsed.port or parsed.username or parsed.password
                    or parsed.path or parsed.query or parsed.fragment or "\\" in value
                    or any(c.isspace() or ord(c) < 32 for c in value)):
                raise ValueError
            try:
                host = str(ipaddress.ip_address(parsed.hostname))
            except ValueError:
                host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
                if "." not in host or len(host) > 253 or not all(re.fullmatch(
                        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")):
                    raise ValueError
            else:
                address = ipaddress.ip_address(host)
                if address.is_unspecified or address.is_multicast or address.is_loopback or address.is_link_local:
                    raise ValueError
            return ("[" + host + "]" if ":" in host else host) + ":" + str(parsed.port)
        except (ValueError, UnicodeError):
            raise ValueError("Expected a WireGuard hostname/IP and UDP port") from None

    @field_validator("publicKey")
    @classmethod
    def public_key(cls, value):
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
        try:
            raw = base64.b64decode(value, validate=True)
            if len(raw) != 32 or raw[-1] & 128 or base64.b64encode(raw).decode() != value:
                raise ValueError
            X25519PrivateKey.from_private_bytes(bytes([42]) * 32).exchange(X25519PublicKey.from_public_bytes(raw))
        except (ValueError, TypeError):
            raise ValueError("Expected a WireGuard public key") from None
        return value

    @field_validator("serverAddresses")
    @classmethod
    def server_addresses(cls, values):
        result = [ipaddress.ip_interface(value) for value in values]
        if {value.version for value in result} != {4, 6} or any(
                not value.ip.is_private or value.ip.is_loopback or value.ip.is_link_local
                or value.ip.is_unspecified or value.ip.is_multicast
                or value.ip in (value.network.network_address, value.network.broadcast_address) for value in result):
            raise ValueError("Expected usable private IPv4 and IPv6 ingress addresses")
        v4 = next(value for value in result if value.version == 4)
        v6 = next(value for value in result if value.version == 6)
        if (not any(v4.network.subnet_of(ipaddress.ip_network(net)) for net in
                    ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
                or not v6.network.subnet_of(ipaddress.ip_network("fc00::/7"))):
            raise ValueError("Ingress requires RFC1918 and ULA device networks")
        return tuple(str(value) for value in sorted(result, key=lambda value: value.version))

    @field_validator("dns")
    @classmethod
    def dns_addresses(cls, values):
        result = tuple(str(ipaddress.ip_address(value)) for value in values)
        if len(set(result)) != len(result) or any(ipaddress.ip_address(value).is_unspecified
                or ipaddress.ip_address(value).is_multicast for value in result):
            raise ValueError("Expected unique DNS IP addresses")
        return result


class WireGuardIngress(WireGuardIngressPublic):
    # Reference only; controller/profile views never reveal the private key.
    privateKeySecretRef: str | None = None
    privateKeySecretVersion: int = Field(default=1, ge=1)


class TLSHealthCheck(Model):
    host: str = Field(min_length=1,max_length=253)
    port: int = Field(default=443,ge=1,le=65535,strict=True)

    @model_validator(mode='after')
    def exact_host(self):
        import re
        self.host=self.host.rstrip('.').encode('idna').decode('ascii').lower()
        if '.' not in self.host or not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',x) for x in self.host.split('.')):
            raise ValueError('Exact TLS health-check hostname required')
        try:ipaddress.ip_address(self.host)
        except ValueError:return self
        raise ValueError('TLS health-check IP literals are forbidden')


class DestinationProfile(Model):
    id: str = Field(min_length=1,max_length=256)
    domains: tuple[str, ...] = ()
    ports: tuple[int, ...] = (443,)
    allowAnyPublicHost: bool = False
    allowUnknownHealth: bool = False
    healthChecks: tuple[TLSHealthCheck,...] = Field(default=(),max_length=8)

    @model_validator(mode='after')
    def authorized_checks(self):
        if (len({(c.host,c.port) for c in self.healthChecks})!=len(self.healthChecks)
                or any(c.port not in self.ports or not (self.allowAnyPublicHost or any(
                    c.host==d or c.host.endswith('.'+d) for d in self.domains)) for c in self.healthChecks)):
            raise ValueError('Health checks must be unique and inside destination permissions')
        return self

    @field_validator("domains")
    @classmethod
    def domain_suffixes(cls, values):
        normalized = []
        for value in values:
            domain = value.rstrip(".").lower().encode("idna").decode("ascii")
            if len(domain) > 253 or "." not in domain or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in domain.split(".")):
                raise ValueError("Expected a domain suffix without wildcard")
            try:
                ipaddress.ip_address(domain)
            except ValueError:
                normalized.append(domain)
            else:
                raise ValueError("Use a domain name, not an IP literal")
        if len(normalized) != len(set(normalized)):
            raise ValueError("Duplicate domain suffix")
        return tuple(normalized)

    @field_validator("ports")
    @classmethod
    def ports_valid(cls, values):
        if not values or any(not 1 <= port <= 65535 for port in values) or len(set(values)) != len(values):
            raise ValueError("Expected unique destination ports")
        return values


class ServiceBinding(Scope):
    id: str = Field(min_length=1, max_length=256)
    # Connection alias from service.yaml; resolved inside the authenticated scope.
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    poolId: str
    destinationProfileId: str
    enabled: bool = True
    allowExitChangeOnPathLoss: bool = False
    allowRotation: bool = False
    ipFamily: Literal["ipv4", "ipv6"] = "ipv4"
    leaseSeconds: int = Field(default=900, ge=30, le=900)
    sessionSeconds: int = Field(default=86400, ge=900, le=604800)


class Controller(Scope):
    vpsId: str


# Fixed loopback/public service endpoints cannot be allocated to data carrier clients.
FIXED_TRANSPORT_PORTS = frozenset({1111, 8443, 22473})


class TransportAddressSpace(Model):
    ipv4Network: str
    ipv6Network: str
    firstTunnel: int = Field(default=10000, ge=1000, le=1000000)
    firstLocalPort: int = Field(default=20000, ge=1024, le=65535)

    @model_validator(mode="after")
    def bounded(self):
        v4, v6 = ipaddress.ip_network(self.ipv4Network), ipaddress.ip_network(self.ipv6Network)
        if (v4.version != 4 or v6.version != 6 or not 16 <= v4.prefixlen <= 30
                or not any(v4.subnet_of(ipaddress.ip_network(net)) for net in
                           ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
                or not v6.subnet_of(ipaddress.ip_network("fc00::/7"))
                or v6.num_addresses < v4.num_addresses
                or self.firstLocalPort + v4.num_addresses // 4 - 1 > 65535):
            raise ValueError("Invalid bounded transport address/port space")
        self.ipv4Network, self.ipv6Network = str(v4), str(v6)
        return self


class TransportAllocation(Model):
    id: str
    gatewayVpsId: str
    exitVpsId: str
    incarnation: int
    active: bool
    revision: int
    entryTunnel: int
    exitTunnel: int
    entryAddress4: str
    exitAddress4: str
    entryAddress6: str
    exitAddress6: str
    localSshPort: int
    routeTable: int


class InternetConfiguration(Model):
    wireguardAccountGuard: bool = False
    deviceLeaseSeconds: int = Field(default=86400, ge=60, le=86400)
    ownerGeneration: int = Field(default=1, ge=1)
    topology: InternetTopology = Field(default_factory=InternetTopology)
    transportAddressSpace: TransportAddressSpace | None = None
    proxies: tuple[ProxyEndpoint, ...] = ()
    ingresses: tuple[WireGuardIngress, ...] = ()
    wireguardDirectProfiles: tuple[DirectProfile,...] = Field(default=(),max_length=32)
    destinations: tuple[DestinationProfile, ...] = ()
    bindings: tuple[ServiceBinding, ...] = ()
    controller: Controller | None = None

    @model_serializer(mode='wrap')
    def optional_account_guard(self,handler):
        value=handler(self)
        # Inactive rollout retains the exact pre-feature persisted/wire shape.
        if not self.wireguardAccountGuard:value.pop('wireguardAccountGuard',None)
        return value

    @model_validator(mode="after")
    def references(self):
        profile_ids={p.id for p in self.wireguardDirectProfiles}
        if len(profile_ids)!=len(self.wireguardDirectProfiles):raise ValueError('Duplicate WG direct profile')
        if any(i.directProfileId is not None and i.directProfileId not in profile_ids for i in self.ingresses):
            raise ValueError('Unknown WG direct profile')
        for values in (tuple(x.vpsId for x in self.ingresses), tuple(x.vpsId for x in self.proxies), tuple(x.id for x in self.destinations),
                       tuple(x.id for x in self.bindings),
                       tuple((x.projectId, x.applicationId, x.environmentId, x.serviceId, x.name)
                             for x in self.bindings)):
            if len(values) != len(set(values)):
                raise ValueError("Duplicate internet configuration identity")
        if sum(len(d.healthChecks) for d in self.destinations)>32:raise ValueError('Too many TLS health checks')
        gateway_roles = {g.vpsId: g.roles for g in self.topology.gateways}
        proxy_ids = {p.vpsId for p in self.proxies}
        if proxy_ids != {ident for ident, roles in gateway_roles.items() if "proxy" in roles}:
            raise ValueError("Every assigned proxy requires exactly one endpoint")
        if any("ingress" not in gateway_roles.get(ingress.vpsId, ()) for ingress in self.ingresses):
            raise ValueError("WireGuard descriptor requires an assigned ingress role")
        pools = {p.id for p in self.topology.pools}
        destinations = {d.id for d in self.destinations}
        if any(b.poolId not in pools or b.destinationProfileId not in destinations for b in self.bindings):
            raise ValueError("Binding references an unknown pool or destination profile")
        return self


class NodeObservation(Model):
    vpsId: str
    revision: int = Field(ge=1)
    generation: int = Field(ge=1)
    sequence: int = Field(ge=1)
    validUntil: float
    ready: bool
    readyExits: tuple[str, ...] = ()
    ipFamilies: tuple[Literal["ipv4", "ipv6"], ...] = ("ipv4",)
    readyTargets: tuple[str, ...] = ()
    targetFamilies: dict[str,list[Literal["ipv4","ipv6"]]] | None = None
    deviceRevision: int = Field(default=0, ge=0)
    deviceValidUntil: float | None = None
    originValidUntil: float | None = None
    gatewayDNS: dict | None = None
    gatewayDNSOperationId: str | None = Field(default=None,min_length=1,max_length=128)
    devicePolicyHash: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")
    state: Literal["ready", "draining", "down", "retired"] = "ready"
    score: float = Field(default=0, ge=0)


    @model_validator(mode='after')
    def gateway_dns_proof(self):
        if self.gatewayDNS is not None:
            from .dns_receipt import validate_receipt
            proof=validate_receipt(self.gatewayDNS,node=self.vpsId,generation=self.generation,revision=self.revision)
            if (self.gatewayDNSOperationId is None or not self.deviceRevision or self.devicePolicyHash is None or self.deviceValidUntil is None
                    or self.deviceValidUntil>proof['validUntil']):raise ValueError('DNS observation has no matching WG authority')
        elif self.gatewayDNSOperationId is not None:raise ValueError('DNS operation has no proof')
        return self


class ResolveRoute(Model):
    bindingId: str = Field(min_length=1, max_length=256)
    routeSessionId: str | None = Field(default=None, max_length=256)
    excludeProxyId: str | None = Field(default=None, max_length=256)
    affinityKey: str | None = Field(default=None, max_length=256)
    forceRotate: bool = False


class ProxyTrust(Model):
    caCertificate: str = Field(min_length=1,max_length=65536,repr=False)
    caFingerprint: str = Field(pattern=r'^[a-f0-9]{64}$')


class RouteDescriptor(Model):
    routeSessionId: str
    proxyId: str
    exitId: str
    proxyUrl: str
    credential: str = Field(repr=False, description='Scoped short-lived credential; response is no-store')
    proxyTrust: ProxyTrust | None = None
    validUntil: float
    revision: int


class ConfigurationView(Model):
    revision: int
    configuration: InternetConfiguration | None
    observations: list[NodeObservation]


class ConfigurationOperation(Model):
    desiredRevision: int
    operationId: str | None
    status: Literal['pending', 'applied', 'superseded', 'needs_attention', 'failed', 'cancelled']


class ProxyVerificationKey(Model):
    vpsId: str
    signingSecretRef: str
    signingSecretVersion: int
    verificationKey: str


class ControllerNode(Model):
    vpsId: str
    name: str
    status: str
    transportHost: str | None
    meshAddress: str | None
    labels: dict[str, str]
    resources: dict | None = None


class ControllerConfiguration(Model):
    issuedAt: float
    validUntil: float
    revision: int
    configuration: InternetConfiguration
    verificationKeys: dict[str, str]
    allocations: list[TransportAllocation]
    retiringNodes: list[str]
    nodes: list[ControllerNode]
    revokedSubjects: list[str]
    disabledBindingIds: list[str]
    observations: list[NodeObservation]


class ObservationReceipt(Model):
    revision: int
    accepted: int


class WGForwardingState(Model):
    ingressId: str
    catalogRevision: int = Field(ge=0)
    catalogHash: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    selections: dict[str, str] = Field(max_length=65536)
    readyUntilByExit: dict[str, float]


class ApplicationConfiguration(Model):
    issuedAt: float
    validUntil: float
    revision: int
    ownerGeneration: int
    topology: InternetTopology
    ingresses: list[WireGuardIngressPublic]
    nodes: list[ControllerNode]
    observations: list[NodeObservation]
    wgForwarding: list[WGForwardingState] = Field(default_factory=list)
    relayTelemetry: list[dict] = Field(default_factory=list)
    transportTelemetry: list[dict] = Field(default_factory=list)
    telemetryScope: str | None = Field(default=None,pattern=r"^[a-f0-9]{64}$")


class CatalogDevice(Model):
    id: str = Field(pattern=r"^dev_[a-f0-9]{32}$")
    publicKey: str
    ipv4: str
    ipv6: str
    enabled: bool
    deleted: bool
    exitPool: list[str] | None
    preferredExitId: str | None
    revision: int = Field(ge=1)

    @field_validator("publicKey")
    @classmethod
    def key(cls, value):
        return WireGuardIngressPublic.public_key(value)


class CatalogSnapshot(Model):
    schemaVersion: Literal[1]
    revision: int = Field(ge=0)
    addressSpace: tuple[str, str]
    devices: list[CatalogDevice] = Field(max_length=65536)
    policyHash: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")

    @model_validator(mode="after")
    def content_hash(self):
        import hashlib, json
        digest = "sha256:" + hashlib.sha256(json.dumps(self.model_dump(mode="json", exclude={"policyHash"}),
            sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
        if digest != self.policyHash:
            raise ValueError("Catalog hash does not match contents")
        if len({device.id for device in self.devices}) != len(self.devices):
            raise ValueError("Duplicate device identity")
        return self


class NodeApplyRequest(Model):
    nodeId: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,70}$")
    revision: int = Field(ge=1, le=4294967295)
    generation: int = Field(ge=1)
    sequence: int = Field(ge=1, le=4294967295)
    catalog: CatalogSnapshot
    selections: dict[str, str] = Field(max_length=65536)
    # Platform-only provenance; never forwarded to native VPN nodes.
    deviceOwners: dict[str, str] = Field(default_factory=dict,max_length=65536)

    @field_validator('deviceOwners')
    @classmethod
    def owner_identities(cls,values):
        for device,owner in values.items():
            if not re.fullmatch(r'dev_[a-f0-9]{32}',device):raise ValueError('Invalid owned device identity')
            if not re.fullmatch(r'[a-zA-Z0-9_:-]{1,256}',owner):raise ValueError('Invalid opaque owner identity')
        return values

    @model_serializer(mode='wrap')
    def optional_owners(self,handler):
        value=handler(self)
        if not self.deviceOwners:value.pop('deviceOwners',None)
        return value


class NodeApplyReceipt(Model):
    nodeId: str
    revision: int
    generation: int
    deviceRevision: int
    devicePolicyHash: str
    validUntil: float
    peers: int = Field(ge=0)
    wireguardMetrics: dict | None = None
    gatewayDNS: dict | None = None

    @model_serializer(mode='wrap')
    def optional_dns(self,handler):
        value=handler(self)
        if self.gatewayDNS is None:value.pop('gatewayDNS',None)
        return value

    @model_validator(mode='after')
    def metrics(self):
        if self.gatewayDNS is not None:
            from .dns_receipt import validate_receipt
            proof=validate_receipt(self.gatewayDNS,node=self.nodeId,generation=self.generation,revision=self.revision)
            if self.peers<1 or proof['validUntil']>self.validUntil:raise ValueError('DNS proof exceeds WG authority')
        if self.wireguardMetrics is not None:
            from .wg_metrics import validate_sample
            if validate_sample(self.wireguardMetrics)['peers']!=self.peers:
                raise ValueError('WG peer metric mismatch')
        return self


class NodeOperation(Model):
    operationId: str
    status: str
    revision: int
    result: NodeApplyReceipt | None = None


class RecordedHttpRoute(Scope):
    id: str = Field(pattern=r'^route_[a-f0-9]{32}$')
    bindingId: str = Field(min_length=1, max_length=256)
    bindingName: str = Field(min_length=1, max_length=63)
    destinationProfileId: str = Field(min_length=1, max_length=256)
    proxyId: str = Field(min_length=1, max_length=256)
    exitId: str = Field(min_length=1, max_length=256)
    sessionValidUntil: float


class HttpRouteInventory(Model):
    """Recorded logical pins, not connection/health/credential authority."""
    revision: int = Field(ge=1)
    generation: int = Field(ge=1)
    issuedAt: float
    validUntil: float
    items: list[RecordedHttpRoute] = Field(max_length=100)
    nextCursor: str | None = Field(default=None, pattern=r'^route_[a-f0-9]{32}$')
