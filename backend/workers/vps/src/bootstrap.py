"""SSH onboarding for Debian/Ubuntu VPS. Secrets travel via private SFTP files."""

from __future__ import annotations
from platform_backend.modules.vps.service import host_dns_label
from platform_backend.infrastructure.ssh import (
    SSHError as BootstrapError,
    connect_ssh as _connect,
    run_ssh as _run,
    upload_file as _upload,
)
import base64
from copy import deepcopy
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import shlex
import tarfile
import time
import httpx
from platform_backend.infrastructure.execution import checkpoint
from .mesh import keypair, wg_config, dns_config
from platform_backend.infrastructure.vps.client import AgentClient, AgentHTTPError


def _private_write(path: Path, value: str):
    checkpoint()
    path.parent.mkdir(parents=True, exist_ok=True, mode=448)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 384)
    os.fchmod(fd, 384)
    with os.fdopen(fd, "w") as stream:
        stream.write(value)


def _agent_archive(source):
    source = Path(source)
    if not (source / "main.py").is_file():
        source = source / "agent"
    if not (source / "main.py").exists():
        raise BootstrapError("Agent source is unavailable")
    import gzip

    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for path in sorted(source.rglob("*.py")):
            if (
                not path.is_file()
                or path.is_symlink()
                or set(path.parts).intersection({"__pycache__", "tests", "build"})
            ):
                continue
            data = path.read_bytes()
            info = tarfile.TarInfo("agent/" + str(path.relative_to(source)))
            info.size = len(data)
            info.mode = 384
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            archive.addfile(info, io.BytesIO(data))
    return gzip.compress(raw.getvalue(), mtime=0)


def _pair(state, name, preferred=None):
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    file = state / "network" / (name + ".key")
    private = preferred or (file.read_text().strip() if file.exists() else keypair()[0])
    public = base64.b64encode(
        X25519PrivateKey.from_private_bytes(base64.b64decode(private))
        .public_key()
        .public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode()
    _private_write(file, private)
    return (private, public)


def _installer(bundle, archive_digest):
    """SSH's sole executor installs Python agent, then delegates host management."""
    quoted = shlex.quote(bundle)
    return f"""#!/bin/sh\nset -eu\numask 077\nBUNDLE={quoted}\ntrap 'rm -rf -- "$BUNDLE"' EXIT\nLOG=/var/log/platform-agent-install.log\ninstall -d -m 700 /etc/platform-agent /opt/platform-agent /var/lib/platform-agent\nprintf '%s  %s\\n' '{archive_digest}' "$BUNDLE/source.tgz" | sha256sum -c - >>"$LOG" 2>&1\nexport DEBIAN_FRONTEND=noninteractive\napt-get update -qq >>"$LOG" 2>&1\napt-get -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold install -y -qq python3-venv >>"$LOG" 2>&1\npython3 -m venv /opt/platform-agent/venv >>"$LOG" 2>&1\n/opt/platform-agent/venv/bin/pip install --disable-pip-version-check fastapi==0.162.0 uvicorn==0.54.0 psutil==7.2.2 opentelemetry-sdk==1.45.2 opentelemetry-exporter-otlp-proto-common==1.45.2 "websockets==16.1.1; python_version < '3.11'" "websockets==17.4; python_version >= '3.11'" >>"$LOG" 2>&1\ntar --no-same-owner -xzf "$BUNDLE/source.tgz" -C /opt/platform-agent\n# Fixed archive mtimes can leave valid-looking bytecode across upgrades.\nfind /opt/platform-agent/agent -type d -name __pycache__ -prune -exec rm -rf -- {{}} +\ninstall -m 600 "$BUNDLE/configuration.json" /etc/platform-agent/bootstrap.json\nPYTHON=/opt/platform-agent/venv/bin/python\n"$PYTHON" /opt/platform-agent/agent/main.py configure --file /etc/platform-agent/bootstrap.json --state-dir /var/lib/platform-agent > /var/lib/platform-agent/bootstrap-result.json\n# A separate supervisor restarts only after the agent CLI journal is durable.\nsystemctl restart platform-agent.service\n"$PYTHON" /opt/platform-agent/agent/main.py configure --file /etc/platform-agent/bootstrap.json --state-dir /var/lib/platform-agent > /var/lib/platform-agent/bootstrap-result.json\nfor attempt in $(seq 1 20); do\n  if systemctl is-active --quiet platform-agent.service; then break; fi\n  sleep 1\ndone\nsystemctl is-active --quiet platform-agent.service\ncat /var/lib/platform-agent/bootstrap-result.json\nrm -rf -- "$BUNDLE"\n"""


def _save_spec(config, host_id, spec):
    from agent.src.modules.configuration import HostConfiguration

    spec = HostConfiguration.model_validate(spec).model_dump(mode="json")
    callback = config.get("_persist_spec")
    if callback:
        spec = callback(host_id, spec)
    else:
        old = config.get("host_specs", {}).get(host_id)
        if old and {k: v for k, v in old.items() if k != "generation"} == {
            k: v for k, v in spec.items() if k != "generation"
        }:
            spec["generation"] = old["generation"]
    spec = HostConfiguration.model_validate(spec).model_dump(mode="json")
    config.setdefault("host_specs", {})[host_id] = spec
    config.setdefault("host_generations", {})[host_id] = spec["generation"]
    return spec


def _http_apply(config, host_id, spec, store=None):
    from copy import deepcopy
    from agent.src.modules.configuration import HostConfiguration

    spec = deepcopy(spec)
    if store:
        from platform_backend.modules.vps.service import persist_spec, audit

        current = store.host(host_id)
        spec["agent"]["token"] = store.decrypt(current["credential"])["agent_token"]
        spec["agent"]["reenroll"] = False
        spec = persist_spec(store, host_id, spec)
        audit(
            store,
            host_id,
            "vps.configuration.network",
            details={"generation": spec["generation"]},
        )
    else:
        lookup = config.get("_current_agent_token")
        if lookup:
            spec["agent"]["token"] = lookup(host_id)
            spec["agent"]["reenroll"] = False
        spec = _save_spec(config, host_id, spec)
    spec = HostConfiguration.model_validate(spec).model_dump(mode="json")
    config.setdefault("host_specs", {})[host_id] = spec
    config.setdefault("host_generations", {})[host_id] = spec["generation"]
    agent = spec["agent"]
    client = AgentClient(f"""http://{agent["bind"]}:{agent["port"]}""", agent["token"])
    compact = json.dumps(spec, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(compact.encode()).hexdigest()
    identity = "config_" + host_id + "_" + digest[:24]
    if config.get("_operation_id"):
        identity += (
            "_" + hashlib.sha256(config["_operation_id"].encode()).hexdigest()[:12]
        )

    def wait_command(command_id, result):
        deadline = time.monotonic() + 1800
        while result.get("status") in ("queued", "running"):
            if time.monotonic() > deadline:
                raise BootstrapError("Agent configuration timed out")
            time.sleep(0.5)
            result = client.request("GET", "/v1/commands/" + command_id)
        if result.get("status") != "succeeded":
            raise BootstrapError("Agent configuration requires attention")

    try:
        try:
            result = client.request(
                "POST",
                "/v1/configurations/apply",
                {"commandId": identity, "configuration": spec},
            )
        except httpx.TransportError:
            try:
                result = client.request("GET", "/v1/commands/" + identity)
            except AgentHTTPError as exc:
                if exc.status_code != 404:
                    raise
                result = client.request(
                    "POST",
                    "/v1/configurations/apply",
                    {"commandId": identity, "configuration": spec},
                )
        wait_command(identity, result)
        observed = client.request("GET", "/v1/configuration")
        if observed.get("phase") == "restart_required":
            before = client.request("GET", "/v1/identity")
            restart = client.request(
                "POST", "/v1/lifecycle/restart", {"commandId": identity + "_restart"}
            )
            previous = restart.get("previousBootId", before.get("bootId"))
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                try:
                    fresh = client.request("GET", "/v1/identity")
                    if fresh.get("bootId") and fresh["bootId"] != previous:
                        break
                except Exception:
                    pass
                time.sleep(1)
            else:
                raise BootstrapError(
                    "Configuration requires agent restart but new process not observed"
                )
            final_id = identity + "_finalize"
            wait_command(
                final_id,
                client.request(
                    "POST",
                    "/v1/configurations/apply",
                    {"commandId": final_id, "configuration": spec},
                ),
            )
            observed = client.request("GET", "/v1/configuration")
        if (
            observed.get("phase") != "applied"
            or observed.get("hostId") != host_id
            or observed.get("desiredGeneration") != spec["generation"]
            or (observed.get("appliedGeneration") != spec["generation"])
            or (observed.get("digest") != digest)
            or (observed.get("drift") != "in_sync")
        ):
            raise BootstrapError(
                "Agent configuration identity, generation or digest not confirmed"
            )
        if store:
            from platform_backend.modules.vps.service import mark_applied

            mark_applied(store, host_id, spec["generation"])
        return observed
    finally:
        client.close()


def bootstrap_host(host, config):
    config = deepcopy(config)
    state = Path(config["state_dir"])
    archive = _agent_archive(config["agent_source_dir"])
    hub = (
        not config.get("mesh_hub_public_key")
        or config.get("hub_host", {}).get("id") == host["id"]
    )
    cidr = config.setdefault("mesh_cidr", "10.77.0.0/24")
    subnet = ipaddress.ip_network(cidr)
    if not subnet.is_private or subnet.version != 4 or subnet.prefixlen != 24:
        raise BootstrapError("Private IPv4 /24 required")
    config.setdefault("mesh_hub_ip", str(subnet[1]))
    config.setdefault("dns_domain", "platform.internal")
    cprivate, cpublic = _pair(state, "controller", config.get("controller_private_key"))
    config.update(controller_private_key=cprivate, controller_public_key=cpublic)
    private, public = _pair(
        state,
        host["id"],
        config.get("mesh_hub_private_key")
        if hub
        else config.get("host_specs", {})
        .get(host["id"], {})
        .get("network", {})
        .get("privateKey"),
    )
    if hub and host.get("mesh_ip") != config["mesh_hub_ip"]:
        raise BootstrapError("First hub must use its reserved mesh address")
    address = config["mesh_hub_ip"] if hub else host["mesh_ip"]
    if ipaddress.ip_address(address) not in subnet or (
        not hub and address in (str(subnet[1]), str(subnet[2]))
    ):
        raise BootstrapError("Reserved mesh address")
    peers = config.setdefault("peers", [])
    if hub:
        config.update(
            mesh_hub_public_key=public,
            mesh_hub_private_key=private,
            mesh_hub_public_host=host["ssh_host"],
            hub_host=host,
        )
        peers = [p for p in peers if p["public_key"] != cpublic] + [
            {"public_key": cpublic, "allowed_ips": [str(subnet[2]) + "/32"]}
        ]
        config["peers"] = peers
        spec_peers = [
            {
                "publicKey": p["public_key"],
                "allowedIps": p["allowed_ips"],
                **({"endpoint": p["endpoint"]} if p.get("endpoint") else {}),
            }
            for p in peers
        ]
    else:
        spec_peers = [
            {
                "publicKey": config["mesh_hub_public_key"],
                "allowedIps": [cidr],
                "endpoint": f"""{config["mesh_hub_public_host"]}:{config.get("mesh_hub_endpoint", 51820)}""",
            }
        ]
    records = config.setdefault("dns_records", {})
    dns_name = (
        host.get("dns_name")
        or f"""{re_safe_name(host["name"])}.vps.{config["dns_domain"]}"""
    )
    records[dns_name] = address
    old = config.get("host_specs", {}).get(host["id"])
    spec = {
        "schemaVersion": 1,
        "hostId": host["id"],
        "generation": (old or {}).get("generation", 0) + 1,
        "packages": {
            "docker": True,
            "compose": True,
            "wireguard": True,
            "dns": True,
            "nginx": True,
        },
        "network": {
            "address": address + "/24",
            "privateKey": private,
            "listenPort": config.get("mesh_hub_endpoint", 51820),
            "peers": spec_peers,
            "hub": hub,
            "cidr": cidr,
        },
        "dns": {
            "hubIp": config["mesh_hub_ip"],
            "domain": config["dns_domain"],
            "records": records if hub else {},
            "serve": hub,
            "split": True,
        },
        "agent": {
            "token": host["agent_token"],
            "bind": address,
            "port": 1111,
            "terminalEnabled": True,
            "reenroll": bool(config.get("reset_agent_identity", False)),
        },
        "ingress": {"enabled": True, "visibility": "private", "listenPorts": [80]},
    }
    if old:
        spec["profile"] = old.get("profile", "debian-docker")
        spec["packages"] = deepcopy(old["packages"])
        spec["ingress"] = deepcopy(old["ingress"])
        spec["agent"]["terminalEnabled"] = old["agent"]["terminalEnabled"]
        spec["policies"] = deepcopy(old.get("policies", {}))
    spec = _save_spec(config, host["id"], spec)
    controller = wg_config(
        cprivate,
        str(subnet[2]) + "/24",
        [
            {
                "public_key": public if hub else config["mesh_hub_public_key"],
                "allowed_ips": [cidr],
                "endpoint": f"""{config["mesh_hub_public_host"]}:{config.get("mesh_hub_endpoint", 51820)}""",
            }
        ],
    )
    _private_write(state / "network" / "wg0.conf", controller)
    client, fingerprint = _connect(host, state)
    bundle = "/tmp/platform-agent-" + os.urandom(12).hex()
    try:
        checkpoint()
        sftp = client.open_sftp()
        try:
            sftp.mkdir(bundle, 448)
            sftp.chmod(bundle, 448)
        finally:
            sftp.close()
        _upload(client, bundle + "/source.tgz", archive)
        _upload(client, bundle + "/configuration.json", json.dumps(spec))
        _upload(
            client,
            bundle + "/install.sh",
            _installer(bundle, hashlib.sha256(archive).hexdigest()),
            448,
        )
        recovered = False
        try:
            output = _run(client, "/bin/sh " + shlex.quote(bundle + "/install.sh"))
        except BootstrapError:
            recovered = True
            # If installation succeeded before the SSH failure, reconnect and
            # verify its receipt against the desired generation and digest.
            client.close()
            client, fingerprint = _connect(host, state)
            output = _run(client, "cat /var/lib/platform-agent/bootstrap-result.json")
        try:
            result = json.loads(output)
        except (TypeError, ValueError):
            raise BootstrapError("Installer returned invalid result") from None
        desired = json.dumps(spec, sort_keys=True, separators=(",", ":"))
        if (
            result.get("phase") != "applied"
            or recovered and (
                result.get("hostId") != host["id"]
                or result.get("appliedGeneration") != spec["generation"]
                or result.get("digest") != hashlib.sha256(desired.encode()).hexdigest()
            )
        ):
            raise BootstrapError("Host configuration is not applied")
    finally:
        client.close()
    if not hub:
        hubid = config["hub_host"]["id"]
        hubspec = config.get("host_specs", {}).get(hubid)
        if not hubspec:
            raise BootstrapError("Upgrade hub agent before adding mesh peers")
        peers = [p for p in peers if p["public_key"] != public] + [
            {"public_key": public, "allowed_ips": [address + "/32"]}
        ]
        config["peers"] = peers
        hubspec = deepcopy(hubspec)
        hubspec["generation"] += 1
        hubspec["network"]["peers"] = [
            {"publicKey": p["public_key"], "allowedIps": p["allowed_ips"]}
            for p in peers
        ]
        hubspec["dns"]["records"] = records
        _http_apply(config, hubid, hubspec)
    config.pop("_persist_spec", None)
    config.pop("_current_agent_token", None)
    config.pop("reset_agent_identity", None)
    return {
        "agent_url": f"""http://{address}:{spec["agent"]["port"]}""",
        "mesh_ip": address,
        "host_key_fingerprint": fingerprint,
        "configuration": result,
        "network": config,
    }


def publish_project_dns(config, records, store=None):
    config = deepcopy(config)
    domain = config.get("dns_domain", "platform.internal")
    for name in records:
        if not name.endswith("." + domain):
            raise BootstrapError("DNS record outside managed zone")
    config.setdefault("dns_records", {}).update(records)
    dns_config(config["mesh_hub_ip"], domain, config["dns_records"])
    host_id = config["hub_host"]["id"]
    spec = deepcopy(config.get("host_specs", {}).get(host_id))
    if not spec:
        raise BootstrapError("Upgrade hub before applying private DNS")
    spec["generation"] += 1
    spec["dns"]["records"] = config["dns_records"]
    _http_apply(config, host_id, spec, store)
    config.pop("_persist_spec", None)
    return config


def re_safe_name(name):
    try:
        return host_dns_label(name)
    except ValueError as exc:
        raise BootstrapError(str(exc)) from exc


def uninstall_agent(host_credentials, network_config, disposition="retain"):
    """Explicit SSH recovery path only; normal detach uses lifecycle API."""
    if disposition not in ("retain", "stop-owned"):
        raise BootstrapError("Unsupported disposition")
    client, fingerprint = _connect(host_credentials, network_config["state_dir"])
    try:
        _run(
            client,
            "systemctl disable --now platform-agent.service; rm -f /etc/platform-agent/agent.env",
        )
    finally:
        client.close()
    return {
        "agentStopped": True,
        "managementStopped": True,
        "agentCredentialRevoked": True,
        "networkRetained": True,
        "containersRetained": disposition == "retain",
        "hostKeyFingerprint": fingerprint,
    }
