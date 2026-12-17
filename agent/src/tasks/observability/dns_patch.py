"""Narrow centrally-approved DNS record patch; never invokes whole host apply."""

import fcntl
import hashlib
import hmac
import ipaddress
import json
import re
import sqlite3
from contextlib import closing
from copy import deepcopy

from pydantic import BaseModel, ConfigDict, Field

from ...modules.configuration import HostConfiguration, HostConfigurator
from ...modules.identity import TokenState

DNS_FILE = "/etc/platform-agent/dnsmasq.conf"

DNS_UNIT = "/etc/systemd/system/platform-dns.service"
DNS_UNIT_TEXT = "[Unit]\nAfter=wg-quick@wg-platform.service\nRequires=wg-quick@wg-platform.service\n[Service]\nExecStart=/usr/sbin/dnsmasq --keep-in-foreground --conf-file=/etc/platform-agent/dnsmasq.conf --pid-file=/run/platform-dns.pid\nRestart=on-failure\n[Install]\nWantedBy=multi-user.target\n"
DNS_ARGV = "/usr/sbin/dnsmasq --keep-in-foreground --conf-file=/etc/platform-agent/dnsmasq.conf --pid-file=/run/platform-dns.pid"
EMPTY_UNIT_PROPERTIES = (
    "DropInPaths",
    "ExecCondition",
    "ExecStartPre",
    "ExecStartPost",
    "ExecStop",
    "ExecStopPost",
    "ExecReload",
    "Wants",
    "Requisite",
    "BindsTo",
    "PartOf",
    "OnFailure",
    "OnSuccess",
    "Upholds",
    "PropagatesStopTo",
    "PropagatesReloadTo",
    "RootDirectory",
    "RootImage",
    "User",
    "Group",
    "Environment",
    "EnvironmentFiles",
    "PIDFile",
    "ConsistsOf",
    "BoundBy",
    "RequiredBy",
    "UpheldBy",
    "RequisiteOf",
    "JoinsNamespaceOf",
    "NetworkNamespacePath",
    "PassEnvironment",
    "BusName",
)
ACTION_PROPERTIES = (
    "FailureAction",
    "SuccessAction",
    "StartLimitAction",
    "JobTimeoutAction",
)
CORE_UNIT_PROPERTIES = (
    "LoadState",
    "ActiveState",
    "NeedDaemonReload",
    "FragmentPath",
    "Type",
    "Restart",
    "ExecStart",
    "Requires",
    "After",
    "Before",
    "Conflicts",
)


def trusted_dns_service(manager):
    if manager.system.read(DNS_UNIT) != DNS_UNIT_TEXT:
        raise ValueError("DNS unit differs from canonical generated service")
    names = (*CORE_UNIT_PROPERTIES, *EMPTY_UNIT_PROPERTIES, *ACTION_PROPERTIES)
    raw = manager.system.run(
        [
            "systemctl",
            "show",
            "platform-dns.service",
            "--no-pager",
            "--property=" + ",".join(names),
        ]
    )
    values = {}
    for line in raw.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key in values or key not in names:
            raise ValueError("DNS loaded service proof is ambiguous")
        values[key] = value
    if not set(CORE_UNIT_PROPERTIES).issubset(values):
        raise ValueError("DNS loaded service proof is incomplete")
    expected = {
        "LoadState": "loaded",
        "ActiveState": "active",
        "NeedDaemonReload": "no",
        "FragmentPath": DNS_UNIT,
        "Type": "simple",
        "Restart": "on-failure",
    }
    if any(values[key] != value for key, value in expected.items()) or any(
        values.get(key, "") for key in EMPTY_UNIT_PROPERTIES
    ):
        raise ValueError(
            "DNS service contains changed execution, hooks or dependencies"
        )
    if any(values.get(key, "none") != "none" for key in ACTION_PROPERTIES):
        raise ValueError("DNS service contains host-level failure actions")
    command = values["ExecStart"]
    if (
        command.count("{") != 1
        or command.count("}") != 1
        or re.findall(r"(?:^|[;{]\s*)path=([^;]+?)\s*;", command)
        != ["/usr/sbin/dnsmasq"]
        or re.findall(r"argv\[\]=([^;]+?)\s*;", command) != [DNS_ARGV]
        or "ignore_errors=no" not in command
    ):
        raise ValueError("DNS loaded executable differs from canonical daemon")
    dependencies = {
        "Requires": {"wg-quick@wg-platform.service", "sysinit.target", "system.slice"},
        "After": {
            "wg-quick@wg-platform.service",
            "sysinit.target",
            "basic.target",
            "system.slice",
            "systemd-journald.socket",
        },
        "Before": {"shutdown.target", "multi-user.target"},
        "Conflicts": {"shutdown.target"},
    }
    for key, allowed in dependencies.items():
        selected = set(values[key].split())
        if not selected.issubset(allowed) or (
            key in ("Requires", "After")
            and "wg-quick@wg-platform.service" not in selected
        ):
            raise ValueError(
                "DNS loaded dependency graph is outside the canonical profile"
            )


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Proof(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hostId: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    generation: int = Field(ge=1)
    recordsHash: str = Field(pattern=r"^[a-f0-9]{64}$")
    fileHash: str = Field(pattern=r"^[a-f0-9]{64}$")
    configurationHash: str = Field(pattern=r"^[a-f0-9]{64}$")


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    old: str
    new: str


class Patch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expectedProof: Proof
    changes: list[Change] = Field(min_length=1, max_length=2)
    zoneId: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    desiredGeneration: int = Field(ge=2)
    desiredConfigurationHash: str = Field(pattern=r"^[a-f0-9]{64}$")


def render(spec):
    dns = spec.dns
    return (
        "\n".join(
            [
                "port=53",
                f"listen-address={dns.hubIp}",
                "bind-interfaces",
                "no-resolv",
                "no-hosts",
                "server=1.1.1.1",
                "server=1.0.0.1",
                f"local=/{dns.domain}/",
                *[
                    f"host-record={name},{address}"
                    for name, address in sorted(dns.records.items())
                ],
            ]
        )
        + "\n"
    )


class Lifecycle:
    def __init__(self, manager, spec):
        self.root, self.token = manager.state.parent, spec.agent.token
        path = self.root / "lifecycle.sqlite3"
        if not path.is_file():
            raise ValueError("Configured lifecycle state is required")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT data FROM identity WHERE id=1").fetchone()
        value = json.loads(row[0]) if row else {}
        if value.get("revoked") or not hmac.compare_digest(
            value.get("activeHash", ""), sha(self.token)
        ):
            raise ValueError(
                "Configuration credentials do not match lifecycle authority"
            )
        self.config_generation = value["configGeneration"]

    def set_config_generation(self, generation):
        TokenState(self.root, self.token).set_config_generation(generation)


def identity(manager, spec):
    return Lifecycle(manager, spec)


def current(manager):
    trusted_dns_service(manager)
    spec = HostConfiguration.model_validate_json(
        (manager.state / "desired.json").read_text()
    )
    status = manager.status()
    if (
        status.get("phase") != "applied"
        or status.get("drift") != "in_sync"
        or status.get("requiresRestart")
        or status.get("appliedGeneration") != spec.generation
        or status.get("desiredGeneration") != spec.generation
        or status.get("digest") != sha(canonical(spec.model_dump(mode="json")))
        or identity(manager, spec).config_generation != spec.generation
        or not spec.dns.serve
        or not manager.system.active("platform-dns")
        or not manager.system.active("wg-quick@wg-platform")
        or manager.system.read(DNS_FILE) != render(spec)
    ):
        raise ValueError("Applied canonical DNS configuration proof is unavailable")
    return spec, status


def proof(manager):
    spec, _ = current(manager)
    return {
        "hostId": spec.hostId,
        "generation": spec.generation,
        "recordsHash": sha(canonical(spec.dns.records)),
        "fileHash": sha(render(spec)),
        "configurationHash": sha(canonical(spec.model_dump(mode="json"))),
    }


def inspect(manager):
    with (manager.state / "apply.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return proof(manager)


def perform(runtime, root, action, payload, *, manager=None):
    request = Patch.model_validate(payload)
    manager = manager or HostConfigurator(
        runtime.settings.state_dir, settings=runtime.settings
    )
    expected = request.expectedProof.model_dump()
    key = sha(canonical(request.model_dump()))
    journal = manager.state / ("observability-dns-" + key + ".json")
    with (manager.state / "apply.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        trusted_dns_service(manager)
        if journal.exists():
            intent = json.loads(journal.read_text())
            if intent["request"] != request.model_dump():
                raise ValueError("DNS patch intent differs")
        else:
            if proof(manager) != expected:
                raise ValueError("Approved DNS proof changed")
            spec, before = current(manager)
            desired = spec.model_dump(mode="json")
            names = [change.name for change in request.changes]
            allowed = {
                site
                + "."
                + request.zoneId.replace("_", "-")
                + ".obs."
                + spec.dns.domain
                for site in ("primary", "recovery")
            }
            if (
                len(set(names)) != len(names)
                or not set(names).issubset(allowed)
                or request.desiredGeneration != spec.generation + 1
            ):
                raise ValueError("DNS patch scope or generation differs")
            for change in request.changes:
                if (
                    spec.dns.records.get(change.name) != change.old
                    or change.old == change.new
                    or ipaddress.ip_address(change.new).version != 4
                    or ipaddress.ip_address(change.new)
                    not in ipaddress.ip_network(spec.network.cidr)
                ):
                    raise ValueError("Approved DNS old value or destination differs")
                desired["dns"]["records"][change.name] = change.new
            desired["generation"] = request.desiredGeneration
            desired = HostConfiguration.model_validate(desired)
            if (
                sha(canonical(desired.model_dump(mode="json")))
                != request.desiredConfigurationHash
            ):
                raise ValueError("Central desired configuration hash differs")
            after = deepcopy(before)
            after.update(
                desiredGeneration=desired.generation,
                appliedGeneration=desired.generation,
                digest=request.desiredConfigurationHash,
                phase="applied",
                drift="in_sync",
            )
            after.setdefault("managedFiles", {})[DNS_FILE] = sha(render(desired))
            applying = deepcopy(before)
            applying.update(
                desiredGeneration=desired.generation,
                digest=request.desiredConfigurationHash,
                phase="applying",
                drift="unknown",
            )
            intent = {
                "request": request.model_dump(),
                "beforeSpec": spec.model_dump(mode="json"),
                "desiredSpec": desired.model_dump(mode="json"),
                "beforeStatus": before,
                "applyingStatus": applying,
                "afterStatus": after,
            }
            runtime.write(journal, canonical(intent))
        old = HostConfiguration.model_validate(intent["beforeSpec"])
        desired = HostConfiguration.model_validate(intent["desiredSpec"])
        actual_spec = HostConfiguration.model_validate_json(
            (manager.state / "desired.json").read_text()
        ).model_dump(mode="json")
        actual_status = json.loads(manager.journal.read_text())
        if actual_spec not in (
            intent["beforeSpec"],
            intent["desiredSpec"],
        ) or actual_status not in (
            intent["beforeStatus"],
            intent["applyingStatus"],
            intent["afterStatus"],
        ):
            raise ValueError("DNS configuration changed outside owned patch")
        for path, digest in intent["beforeStatus"].get("managedFiles", {}).items():
            if path != DNS_FILE and sha(manager.system.read(path) or "") != digest:
                raise ValueError("Unrelated managed file drift blocks DNS patch")
        if (
            intent["beforeStatus"].get("resolverSymlink")
            and manager.system.link_target("/etc/resolv.conf")
            != intent["beforeStatus"]["resolverSymlink"]
        ):
            raise ValueError("Resolver changed outside DNS patch")
        if manager.system.read(DNS_FILE) not in (render(old), render(desired)):
            raise ValueError("DNS file changed outside owned patch")
        token = identity(manager, old)
        if token.config_generation not in (old.generation, desired.generation):
            raise ValueError("Lifecycle generation changed outside DNS patch")
        if (
            actual_spec == intent["desiredSpec"]
            and actual_status == intent["afterStatus"]
            and token.config_generation == desired.generation
        ):
            return {**proof(manager), "applied": True}
        if not manager.system.active("wg-quick@wg-platform"):
            raise ValueError(
                "DNS dependency is inactive; narrow patch cannot start network"
            )
        candidate = manager.state / ("observability-dns-" + key + ".conf")
        runtime.write(candidate, render(desired))
        manager.system.run(["dnsmasq", "--test", "--conf-file=" + str(candidate)])
        trusted_dns_service(manager)
        runtime.write(manager.state / "desired.json", canonical(intent["desiredSpec"]))
        runtime.write(manager.journal, canonical(intent["applyingStatus"]))
        runtime.write(manager.system.path(DNS_FILE), render(desired))
        trusted_dns_service(manager)
        manager.system.run(["systemctl", "restart", "platform-dns"])
        token.set_config_generation(desired.generation)
        runtime.write(manager.journal, canonical(intent["afterStatus"]))
        return {**proof(manager), "applied": True}
