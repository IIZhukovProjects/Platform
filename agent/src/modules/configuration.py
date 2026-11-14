import base64
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import time
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..infrastructure.errors import ConfigurationError
from ..infrastructure.system import System
from ..settings import Settings


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Packages(Spec):
    docker: bool = True
    compose: bool = True
    wireguard: bool = True
    dns: bool = True
    nginx: bool = False


class Peer(Spec):
    publicKey: str
    allowedIps: list[str]
    endpoint: str | None = None


class Network(Spec):
    address: str
    privateKey: str = Field(repr=False, json_schema_extra={"writeOnly": True})
    listenPort: int = Field(default=51820, ge=1, le=65535)
    peers: list[Peer] = Field(default_factory=list)
    hub: bool = False
    cidr: str = "10.77.0.0/24"

    @model_validator(mode="after")
    def validate_network(self):
        network = ipaddress.ip_network(self.cidr)
        address = ipaddress.ip_interface(self.address)
        if (
            network.version != 4
            or not network.is_private
            or network.prefixlen != 24
            or address.ip not in network
        ):
            raise ValueError("Requires a private IPv4 /24 address")
        for key in [self.privateKey, *[p.publicKey for p in self.peers]]:
            if len(base64.b64decode(key, validate=True)) != 32:
                raise ValueError("Invalid WireGuard key")
        for peer in self.peers:
            for cidr in peer.allowedIps:
                allowed = ipaddress.ip_network(cidr, strict=False)
                if allowed.version != 4 or not allowed.subnet_of(network):
                    raise ValueError("Peer route outside mesh")
            if peer.endpoint and not re.fullmatch(
                r"[A-Za-z0-9.\-:\[\]]+:\d+", peer.endpoint
            ):
                raise ValueError("Invalid peer endpoint")
        return self


class DNS(Spec):
    hubIp: str = "10.77.0.1"
    domain: str = "platform.internal"
    records: dict[str, str] = Field(default_factory=dict)
    serve: bool = False
    split: bool = True

    @model_validator(mode="after")
    def names(self):
        ipaddress.ip_address(self.hubIp)
        if not re.fullmatch(r"[a-z0-9.-]+", self.domain):
            raise ValueError("Invalid DNS domain")
        for name, address in self.records.items():
            if not re.fullmatch(r"[a-z0-9.-]+", name) or not name.endswith(
                "." + self.domain
            ):
                raise ValueError("Record outside managed zone")
            ipaddress.ip_address(address)
        return self


class Agent(Spec):
    token: str = Field(min_length=24, repr=False, json_schema_extra={"writeOnly": True})
    bind: str
    port: Literal[1111] = 1111
    terminalEnabled: bool = True
    reenroll: bool = False


class Policies(Spec):
    preserveSsh: Literal[True] = True
    preserveDefaultRoute: Literal[True] = True


class Ingress(Spec):
    enabled: bool = False
    visibility: Literal["private"] = "private"
    listenPorts: list[int] = Field(default_factory=lambda: [80])

    @field_validator("listenPorts")
    @classmethod
    def validate_ports(cls, ports):
        if any(not 1 <= port <= 65535 or port == 1111 for port in ports):
            raise ValueError("Port 1111 is reserved for agent management")
        return ports


class HostConfiguration(Spec):
    schemaVersion: Literal[1] = 1
    hostId: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    generation: int = Field(ge=1)
    profile: Literal["debian-docker"] = "debian-docker"
    packages: Packages = Field(default_factory=Packages)
    network: Network
    dns: DNS = Field(default_factory=DNS)
    agent: Agent
    policies: Policies = Field(default_factory=Policies)
    ingress: Ingress = Field(default_factory=Ingress)

    @model_validator(mode="after")
    def coherent(self):
        address = ipaddress.ip_interface(self.network.address).ip
        if ipaddress.ip_address(self.agent.bind) != address:
            raise ValueError("Agent must bind assigned private IP")
        if ipaddress.ip_address(self.dns.hubIp) not in ipaddress.ip_network(
            self.network.cidr
        ):
            raise ValueError("DNS outside mesh")
        if not re.fullmatch(r"[A-Za-z0-9_-]{24,256}", self.agent.token):
            raise ValueError("Invalid token encoding")
        if self.network.hub != self.dns.serve:
            raise ValueError("Hub must serve private DNS")
        if not self.packages.wireguard or (self.dns.serve and not self.packages.dns):
            raise ValueError("Missing required network package")
        if self.ingress.enabled and not self.packages.nginx:
            raise ValueError("Ingress requires nginx")
        return self


class HostConfigurator:
    implementation_version = 4
    stages = ("preflight", "packages", "network", "dns", "ingress", "agent")

    def __init__(self, state_dir, system=None, *, settings=None):
        self.state = Path(state_dir) / "configuration"
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.settings = settings or Settings.load(require_token=False)
        self.system = system or System(settings=self.settings)
        self.files = System(self.state, settings=self.settings)
        self.journal = self.state / "status.json"

    def status(self):
        value = (
            json.loads(self.journal.read_text())
            if self.journal.exists()
            else {
                "desiredGeneration": None,
                "appliedGeneration": None,
                "phase": "unconfigured",
                "drift": "unknown",
                "stages": {},
            }
        )
        if (
            value.get("phase") != "unconfigured"
            and value.get("implementationVersion") != self.implementation_version
        ):
            value["drift"] = "detected"
        if (
            value.get("resolverSymlink")
            and self.system.link_target("/etc/resolv.conf") != value["resolverSymlink"]
        ):
            value["drift"] = "detected"
        for path, digest in value.get("managedFiles", {}).items():
            if (
                hashlib.sha256((self.system.read(path) or "").encode()).hexdigest()
                != digest
            ):
                value["drift"] = "detected"
        return value

    def save(self, value):
        self.files.write("status.json", json.dumps(value))

    def apply(self, configuration):
        spec = (
            configuration
            if isinstance(configuration, HostConfiguration)
            else HostConfiguration.model_validate(configuration)
        )
        serialized = json.dumps(
            spec.model_dump(), sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256(serialized.encode()).hexdigest()
        with open(self.state / "apply.lock", "a") as lock:
            os.chmod(self.state / "apply.lock", 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX)
            old = self.status()
            if old.get("hostId") and old["hostId"] != spec.hostId:
                raise ConfigurationError("Host identity mismatch")
            generation = old.get("desiredGeneration") or 0
            if spec.generation < generation:
                raise ConfigurationError("Stale configuration generation")
            if spec.generation == generation and old.get("digest") != digest:
                raise ConfigurationError("Generation payload conflict")
            if (
                spec.generation == generation
                and old.get("digest") == digest
                and old.get("phase") == "applied"
                and old.get("drift") == "in_sync"
            ):
                return old
            self.files.write("desired.json", serialized)
            state = {
                "hostId": spec.hostId,
                "implementationVersion": self.implementation_version,
                "desiredGeneration": spec.generation,
                "appliedGeneration": old.get("appliedGeneration"),
                "digest": digest,
                "phase": "applying",
                "drift": "unknown",
                "stages": {},
                "updatedAt": time.time(),
                "requiresRestart": False,
                "reenrolledGeneration": old.get("reenrolledGeneration"),
                "packageFlags": old.get("packageFlags"),
            }
            self.save(state)
            for stage in self.stages:
                state["stages"][stage] = {"status": "running"}
                self.save(state)
                try:
                    getattr(self, stage)(spec, state)
                except Exception:
                    state["stages"][stage] = {"status": "failed"}
                    state["phase"] = "failed"
                    state["errorCode"] = "HOST_CONFIG_" + stage.upper()
                    self.save(state)
                    raise ConfigurationError(state["errorCode"]) from None
                state["stages"][stage].update(status="succeeded")
                self.save(state)
            state["phase"] = (
                "restart_required" if state["requiresRestart"] else "applied"
            )
            if not state["requiresRestart"]:
                state["appliedGeneration"] = spec.generation
            state["drift"] = (
                "pending_restart" if state["requiresRestart"] else "in_sync"
            )
            state["managedFiles"] = {
                path: hashlib.sha256(
                    (self.system.read(path) or "").encode()
                ).hexdigest()
                for path in (
                    "/etc/wireguard/wg-platform.conf",
                    "/etc/platform-agent/dnsmasq.conf",
                    "/etc/platform-agent/agent.env",
                    "/etc/systemd/resolved.conf.d/90-platform-upstream.conf",
                    "/etc/systemd/system/wg-quick@wg-platform.service.d/dns.conf",
                    "/etc/systemd/system/platform-agent.service",
                )
                if self.system.read(path) is not None
            }
            self.save(state)
            if not state["requiresRestart"]:
                from .identity import TokenState

                TokenState(self.state.parent, spec.agent.token).set_config_generation(
                    spec.generation
                )
            return state

    def preflight(self, s, state):
        release = self.system.read("/etc/os-release") or ""
        if not any(
            x in release
            for x in ("ID=ubuntu", "ID=debian", 'ID="ubuntu"', 'ID="debian"')
        ):
            raise ConfigurationError("Unsupported OS")
        for route in json.loads(self.system.run(["ip", "-j", "-4", "route", "show"])):
            dest = route.get("dst", "default")
            if dest == "default" or route.get("dev") == "wg-platform":
                continue
            if ipaddress.ip_network(dest, strict=False).overlaps(
                ipaddress.ip_network(s.network.cidr)
            ):
                raise ConfigurationError("Route overlap")
        if s.packages.nginx and self.system.active("nginx"):
            raise ConfigurationError(
                "Existing nginx service conflicts with managed ingress"
            )
        if s.dns.serve:
            listeners = self.system.run(["ss", "-H", "-lun", "sport", "=", "53"])
            if "0.0.0.0:53" in listeners or "*:53" in listeners:
                raise ConfigurationError("Existing wildcard DNS listener")

    def packages(self, s, state):
        wanted = ["python3-venv"]
        if s.packages.docker:
            wanted += ["docker.io"]
        if s.packages.compose:
            wanted += ["docker-compose-v2"]
        if s.packages.wireguard:
            wanted += ["wireguard-tools", "iptables"]
        if s.packages.dns:
            wanted += ["dnsmasq-base"]
        if s.packages.nginx:
            wanted += ["nginx"]
        flags = s.packages.model_dump()
        if state.get("packageFlags") == flags:
            try:
                observed = self.system.run(
                    [
                        "dpkg-query",
                        "-W",
                        "-f=${binary:Package}\t${db:Status-Abbrev}\t${Version}\n",
                        *wanted,
                    ]
                )
            except ConfigurationError:
                observed = ""
            versions = {}
            for line in observed.splitlines():
                parts = line.split("\t")
                if len(parts) == 3 and parts[1].strip() == "ii":
                    versions[parts[0].split(":")[0]] = parts[2]
            if all(name in versions for name in wanted):
                state["packageVersions"] = versions
                state["stages"]["packages"]["action"] = "skipped_installed"
                return
        if s.packages.nginx:
            self.system.run(["systemctl", "mask", "--runtime", "nginx.service"])
        policy = "/usr/sbin/policy-rc.d"
        created = self.system.read(policy) is None
        if created:
            self.system.write(policy, "#!/bin/sh\nexit 101\n", 0o755)
        try:
            self.system.run(["apt-get", "update", "-qq"])
            self.system.run(["apt-get", "install", "-y", "-qq", *wanted])
        finally:
            if created:
                self.system.remove(policy)
        if s.packages.docker:
            self.system.run(["systemctl", "enable", "--now", "docker"])
        versions = self.system.run(
            ["dpkg-query", "-W", "-f=${binary:Package}=${Version}\n", *wanted]
        )
        state["packageVersions"] = dict(
            line.split("=", 1) for line in versions.splitlines() if "=" in line
        )
        state["packageFlags"] = flags

    def network(self, s, state):
        n = s.network
        lines = [
            "[Interface]",
            f"PrivateKey = {n.privateKey}",
            f"Address = {n.address}",
            f"ListenPort = {n.listenPort}",
        ]
        if n.hub:
            script = forwarding_script(n.cidr)
            self.system.write("/usr/local/lib/platform-mesh-forward", script, 0o700)
            self.system.write(
                "/etc/systemd/system/platform-mesh-forward.service",
                "[Unit]\nAfter=wg-quick@wg-platform.service\n"
                "BindsTo=wg-quick@wg-platform.service\n"
                "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
                "ExecStart=/bin/sh /usr/local/lib/platform-mesh-forward up\n"
                "ExecStop=/bin/sh /usr/local/lib/platform-mesh-forward down\n"
                "[Install]\nWantedBy=multi-user.target\n",
                0o644,
            )
            self.system.run(["systemctl", "daemon-reload"])
        for peer in n.peers:
            lines += [
                "",
                "[Peer]",
                f"PublicKey = {peer.publicKey}",
                "AllowedIPs = " + ", ".join(peer.allowedIps),
            ]
            if peer.endpoint:
                lines += [f"Endpoint = {peer.endpoint}", "PersistentKeepalive = 25"]
        self.system.write("/etc/wireguard/wg-platform.conf", "\n".join(lines) + "\n")
        if self.system.active("wg-quick@wg-platform"):
            stripped = "\n".join(
                line for line in lines if not line.startswith("Address = ")
            )
            self.system.run(
                ["wg", "syncconf", "wg-platform", "/dev/stdin"], input=stripped + "\n"
            )
        else:
            self.system.run(["systemctl", "start", "wg-quick@wg-platform"])
        self.system.run(["systemctl", "enable", "wg-quick@wg-platform"])
        if n.hub:
            self.system.write(
                "/etc/sysctl.d/91-platform-mesh.conf", "net.ipv4.ip_forward=1\n"
            )
            self.system.run(["sysctl", "-w", "net.ipv4.ip_forward=1"])
            self.system.run(["systemctl", "enable", "platform-mesh-forward"])
            self.system.run(["systemctl", "restart", "platform-mesh-forward"])

    def dns(self, s, state):
        d = s.dns
        if d.serve:
            lines = [
                "port=53",
                f"listen-address={d.hubIp}",
                "bind-interfaces",
                "no-resolv",
                "no-hosts",
                "server=1.1.1.1",
                "server=1.0.0.1",
                f"local=/{d.domain}/",
            ]
            lines += [
                f"host-record={name},{address}"
                for name, address in sorted(d.records.items())
            ]
            self.system.write(
                "/etc/platform-agent/dnsmasq.conf", "\n".join(lines) + "\n"
            )
            self.system.write(
                "/etc/systemd/system/platform-dns.service",
                "[Unit]\nAfter=wg-quick@wg-platform.service\nRequires=wg-quick@wg-platform.service\n[Service]\nExecStart=/usr/sbin/dnsmasq --keep-in-foreground --conf-file=/etc/platform-agent/dnsmasq.conf --pid-file=/run/platform-dns.pid\nRestart=on-failure\n[Install]\nWantedBy=multi-user.target\n",
                0o644,
            )
            self.system.run(["systemctl", "daemon-reload"])
            self.system.run(["systemctl", "enable", "platform-dns"])
            self.system.run(["systemctl", "restart", "platform-dns"])
        if d.split:
            self.ensure_resolver(state)
            self.system.write(
                "/etc/systemd/system/wg-quick@wg-platform.service.d/dns.conf",
                f"[Service]\nExecStartPost=/usr/bin/resolvectl dns wg-platform {d.hubIp}\nExecStartPost=/usr/bin/resolvectl domain wg-platform ~{d.domain}\nExecStopPost=-/usr/bin/resolvectl revert wg-platform\n",
                0o644,
            )
            self.system.run(["systemctl", "daemon-reload"])
            self.system.run(["resolvectl", "dns", "wg-platform", d.hubIp])
            self.system.run(["resolvectl", "domain", "wg-platform", "~" + d.domain])
            state["dnsResolver"] = "systemd-resolved"

    def ensure_resolver(self, state):
        backup = "/etc/platform-agent/resolv.conf.original"
        original = self.system.read(backup)
        if original is None:
            original = self.system.read("/etc/resolv.conf") or ""
            self.system.write(backup, original)
        servers = []
        for line in original.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "nameserver":
                try:
                    address = ipaddress.ip_address(parts[1])
                except ValueError:
                    continue
                if not address.is_loopback and not address.is_unspecified:
                    servers.append(str(address))
        if not self.system.active("systemd-resolved"):
            if not any(
                self.system.read(path) is not None
                for path in (
                    "/lib/systemd/system/systemd-resolved.service",
                    "/usr/lib/systemd/system/systemd-resolved.service",
                )
            ):
                self.system.run(["apt-get", "install", "-y", "-qq", "systemd-resolved"])
            self.system.run(["systemctl", "enable", "--now", "systemd-resolved"])
        if servers:
            path = "/etc/systemd/resolved.conf.d/90-platform-upstream.conf"
            text = "[Resolve]\nDNS=" + " ".join(dict.fromkeys(servers)) + "\n"
            if self.system.read(path) != text:
                self.system.write(path, text, 0o644)
                self.system.run(["systemctl", "restart", "systemd-resolved"])
        target = "/run/systemd/resolve/stub-resolv.conf"
        if self.system.link_target("/etc/resolv.conf") != target:
            self.system.symlink("/etc/resolv.conf", target)
        state["resolverSymlink"] = target

    def ingress(self, s, state):
        if not s.ingress.enabled:
            if self.system.active("platform-ingress"):
                self.system.run(["systemctl", "disable", "--now", "platform-ingress"])
            return
        ports = s.ingress.listenPorts
        if not ports or any(not 1 <= port <= 65535 for port in ports):
            raise ConfigurationError("Invalid ingress port")
        self.system.run(["systemctl", "disable", "nginx"])
        self.system.run(["systemctl", "mask", "nginx"])
        config = "/etc/platform-agent/ingress/nginx.conf"
        if self.system.read(config) is None:
            listen = " ".join(
                f"listen {s.agent.bind}:{port}; listen 127.0.0.1:{port};"
                for port in ports
            )
            self.system.write(
                config,
                f"pid /var/lib/platform-agent/ingress/nginx.pid;\nevents {{}}\nhttp {{ server {{ {listen} return 404; }} }}\n",
                0o600,
            )
        self.system.path("/var/lib/platform-agent/ingress").mkdir(
            parents=True, exist_ok=True
        )
        unit = '[Unit]\nDescription=Platform private ingress\nAfter=wg-quick@wg-platform.service\nRequires=wg-quick@wg-platform.service\n[Service]\nExecStart=/usr/sbin/nginx -c /etc/platform-agent/ingress/nginx.conf -g "daemon off;"\nExecReload=/usr/sbin/nginx -s reload -c /etc/platform-agent/ingress/nginx.conf\nRestart=on-failure\n[Install]\nWantedBy=multi-user.target\n'
        self.system.write("/etc/systemd/system/platform-ingress.service", unit, 0o644)
        self.system.run(["nginx", "-t", "-c", config])
        self.system.run(["systemctl", "daemon-reload"])
        self.system.run(["systemctl", "enable", "--now", "platform-ingress"])

    def agent(self, s, state):
        a = s.agent
        env = f"PLATFORM_AGENT_TOKEN={a.token}\nPLATFORM_AGENT_STATE_DIR=/var/lib/platform-agent\nPLATFORM_AGENT_HOST={a.bind}\nPLATFORM_AGENT_PORT={a.port}\nPLATFORM_AGENT_WG_CIDR={s.network.cidr}\nPLATFORM_AGENT_PRIVATE_IP={a.bind}\nPLATFORM_AGENT_DNS_IP={s.dns.hubIp}\nPLATFORM_AGENT_TERMINAL_ENABLED={str(a.terminalEnabled).lower()}\n"
        path = "/etc/platform-agent/agent.env"
        previous = self.system.read(path)
        if (
            previous
            and "PLATFORM_AGENT_TOKEN=" + a.token + "\n" not in previous
            and not a.reenroll
        ):
            from .identity import TokenState

            if not (self.state.parent / "lifecycle.sqlite3").exists() or not TokenState(
                self.state.parent, a.token
            ).verify(a.token):
                raise ConfigurationError(
                    "Credential changes require explicit reenrollment"
                )
        self.system.write(path, env)
        if a.reenroll and state.get("reenrolledGeneration") != s.generation:
            from .identity import TokenState, reset_token_state

            if not (self.state.parent / "lifecycle.sqlite3").exists() or not TokenState(
                self.state.parent, a.token
            ).verify(a.token):
                reset_token_state(self.state.parent, a.token)
            state["reenrolledGeneration"] = s.generation
            self.save(state)
        self.system.write(
            "/usr/local/lib/platform-agent/firewall.sh",
            agent_firewall_script(s.network.cidr, a.bind),
            0o700,
        )
        firewall_unit = "[Unit]\nDescription=Platform agent management firewall\nAfter=wg-quick@wg-platform.service docker.service\nBefore=platform-agent.service\n[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/sh /usr/local/lib/platform-agent/firewall.sh\n[Install]\nWantedBy=multi-user.target\n"
        self.system.write(
            "/etc/systemd/system/platform-agent-firewall.service", firewall_unit, 0o644
        )
        self.system.run(["systemctl", "daemon-reload"])
        self.system.run(["systemctl", "enable", "platform-agent-firewall"])
        if self.system.active("platform-agent-firewall"):
            self.system.run(["/bin/sh", "/usr/local/lib/platform-agent/firewall.sh"])
        else:
            self.system.run(["systemctl", "start", "platform-agent-firewall"])
        unit = "[Unit]\nDescription=Platform VPS agent\nAfter=wg-quick@wg-platform.service platform-agent-firewall.service\nRequires=wg-quick@wg-platform.service platform-agent-firewall.service\n[Service]\nEnvironmentFile=/etc/platform-agent/agent.env\nExecStart=/opt/platform-agent/venv/bin/python /opt/platform-agent/agent/main.py\nRestart=on-failure\nKillMode=control-group\nUMask=0077\n[Install]\nWantedBy=multi-user.target\n"
        old = self.system.read("/etc/systemd/system/platform-agent.service")
        self.system.write("/etc/systemd/system/platform-agent.service", unit, 0o644)
        self.system.run(["systemctl", "daemon-reload"])
        self.system.run(["systemctl", "enable", "platform-agent"])
        if not self.system.active("platform-agent"):
            self.system.run(["systemctl", "start", "platform-agent"])
        elif old != unit or previous != env:
            state["requiresRestart"] = True


def forwarding_script(cidr):
    ipaddress.ip_network(cidr)
    return f"""#!/bin/sh
set -eu
for chain in DOCKER-USER FORWARD; do
 iptables -w -n -L "$chain" >/dev/null 2>&1 || continue
 if [ "${{1:-up}}" = down ]; then
  while iptables -w -C "$chain" -i wg-platform -o wg-platform -s {cidr} -d {cidr} -j ACCEPT 2>/dev/null; do
   iptables -w -D "$chain" -i wg-platform -o wg-platform -s {cidr} -d {cidr} -j ACCEPT
  done
 elif ! iptables -w -C "$chain" -i wg-platform -o wg-platform -s {cidr} -d {cidr} -j ACCEPT 2>/dev/null; then
  iptables -w -I "$chain" 1 -i wg-platform -o wg-platform -s {cidr} -d {cidr} -j ACCEPT
 fi
done
"""


def agent_firewall_script(cidr, address):
    network = ipaddress.ip_network(cidr)
    host = ipaddress.ip_address(address)
    if network.version != 4 or host not in network:
        raise ConfigurationError("Invalid management network")
    return f"""#!/bin/sh
set -eu
# Atomic replacement of our own chain; other firewall policy is retained.
iptables-restore --wait --noflush <<'RULES'
*filter
:PLATFORM-AGENT - [0:0]
-F PLATFORM-AGENT
-A PLATFORM-AGENT -i wg-platform -s {network} -d {host} -j ACCEPT
-A PLATFORM-AGENT -i lo -s {host} -d {host} -j ACCEPT
-A PLATFORM-AGENT -j DROP
COMMIT
RULES
iptables -w -C INPUT -p tcp --dport 1111 -j PLATFORM-AGENT 2>/dev/null || iptables -w -I INPUT 1 -p tcp --dport 1111 -j PLATFORM-AGENT
# Published Docker ports must not shadow the management port.
if iptables -w -n -L DOCKER-USER >/dev/null 2>&1; then
 # DNAT identifies published Docker ports. Ordinary WireGuard forwarding
 # to another VPS's agent has no destination translation.
 iptables -w -C DOCKER-USER -p tcp -m conntrack --ctstate DNAT --ctorigdstport 1111 -j DROP 2>/dev/null || iptables -w -I DOCKER-USER 1 -p tcp -m conntrack --ctstate DNAT --ctorigdstport 1111 -j DROP
 while iptables -w -C DOCKER-USER -p tcp -m conntrack --ctorigdstport 1111 -j DROP 2>/dev/null; do
  iptables -w -D DOCKER-USER -p tcp -m conntrack --ctorigdstport 1111 -j DROP
 done
fi
"""
