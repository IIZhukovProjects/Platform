"""Secret-free evidence for CLI-installed control-plane runtime bundles.

This inspects native runtime roots, not catalog labels. Unknown layouts block
migration; installation paths, environments and credential contents stay private.
"""

import hashlib
import ipaddress
import json
import os
import re
import socket
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import psutil

RUNTIME = re.compile(r"ctl-[a-f0-9]{16}\Z")
ROLES = frozenset(("api", "ui", "vps", "projects", "documentation", "delivery", "data-access", "data-infra"))
MAX_FILE = 4 * 1024 * 1024
MAX_STATE = 16 * 1024 * 1024
MAX_ENTRIES = 4096


def digest(value):
    if not isinstance(value, bytes):
        value = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(value).hexdigest()


def private_file(path, maximum=MAX_FILE):
    path = Path(path)
    if path.resolve() != path or not path.is_file() or path.stat().st_size > maximum:
        raise ValueError("Unsupported installation file")
    return path.read_bytes()


def tree_files(directory):
    directory = Path(directory)
    if directory.resolve() != directory or not directory.is_dir():
        raise ValueError("Unsupported installation directory")
    result, total = {}, 0
    for path in sorted(directory.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("Unsupported installation entry")
        if path.is_dir():
            continue
        raw = private_file(path)
        total += len(raw)
        if total > MAX_STATE or len(result) >= MAX_ENTRIES:
            raise ValueError("Installation state exceeds migration limit")
        result[str(path.relative_to(directory))] = raw
    return result


def metadata_endpoint(raw):
    parsed = urlsplit(raw)
    if parsed.scheme not in ("postgresql", "postgresql+psycopg") or parsed.fragment:
        raise ValueError("Unsupported metadata endpoint")
    query = parse_qs(parsed.query)
    if any(key in query for key in ("service", "hostaddr")):
        raise ValueError("Unsupported metadata endpoint")
    host = query.get("host", [parsed.hostname])
    port = query.get("port", [str(parsed.port or 5432)])
    if len(host) != 1 or len(port) != 1 or not host[0] or "," in host[0]:
        raise ValueError("Ambiguous metadata endpoint")
    number = int(port[0])
    if not 1 <= number <= 65535:
        raise ValueError("Unsupported metadata port")
    return host[0], number, parsed.path.lstrip("/")


def containers(runtime, identity):
    ids = runtime.run(["docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=pd-" + identity]).decode().split()
    if not ids:
        return {}
    if any(not re.fullmatch("[a-f0-9]{12,64}", value) for value in ids):
        raise ValueError("Invalid native container identity")
    rows = json.loads(runtime.run(["docker", "inspect", *ids]))
    result = {}
    for row in rows:
        role = row["Config"]["Labels"]["com.docker.compose.service"]
        if role in result:
            raise ValueError("Ambiguous native control placement")
        result[role] = row
    return result


def installation(runtime, identity):
    if not RUNTIME.fullmatch(identity):
        raise ValueError("Unsupported control runtime identity")
    root = runtime.root / "instances" / identity
    raw = private_file(root / "compose.json")
    compose = json.loads(raw)
    services = compose["services"]
    rows = containers(runtime, identity)
    blockers = []
    if set(services) != set(rows) or not services:
        blockers.append("Native compose and installed control components differ")
    unknown = set(services) - ROLES
    if unknown:
        blockers.append("VPN or unsupported control components require a separate pipeline")
    directories = set()
    environments = []
    for role, spec in services.items():
        if role not in ROLES:
            continue
        env = spec.get("environment", {})
        if not isinstance(env, dict):
            blockers.append("Unsupported control environment layout")
            continue
        if role != "ui":
            environments.append(env)
        for binding in spec.get("volumes", []):
            if not isinstance(binding, str):
                blockers.append("Unsupported control bind layout")
                continue
            parts = binding.split(":")
            if len(parts) not in (2, 3):
                blockers.append("Unsupported control bind layout")
                continue
            source, target = parts[:2]
            if target == "/state" and len(parts) == 2:
                directories.add(source)
            elif target != "/registry-client" or parts[2:] != ["ro"]:
                blockers.append("Builder or unsupported writable bind needs a dedicated transfer")
        if spec.get("privileged") or spec.get("devices") or spec.get("cap_add"):
            blockers.append("Privileged or network-control components cannot be migrated")
        row = rows.get(role)
        if row and not re.fullmatch("sha256:[a-f0-9]{64}", row.get("Image", "")):
            blockers.append("Control image identity is not immutable")
    state_fingerprint, config_hash, endpoint_hash = None, None, None
    auxiliary_fingerprint, state_bytes = None, 0
    if len(directories) != 1:
        blockers.append("Expected exactly one canonical control-state bind")
    else:
        directory = Path(next(iter(directories)))
        try:
            files = tree_files(directory)
            state_fingerprint = digest({name: digest(raw) for name, raw in files.items()})
            state_bytes = sum(len(raw) for raw in files.values())
            auxiliary = directory.parent / "registry-client"
            if any("/registry-client:ro" in mount for spec in services.values() for mount in spec.get("volumes", []) if isinstance(mount, str)):
                auxiliary_files = tree_files(auxiliary)
                auxiliary_fingerprint = digest({name: digest(raw) for name, raw in auxiliary_files.items()})
                state_bytes += sum(len(raw) for raw in auxiliary_files.values())
            config_hash = digest(private_file(directory.parent / "config.env"))
        except (ValueError, OSError):
            blockers.append("Canonical control-state files cannot be safely captured")
    try:
        endpoints = {metadata_endpoint(env["DATABASE_URL"]) for env in environments}
        if len(endpoints) != 1:
            raise ValueError("Different metadata endpoints")
        endpoint = next(iter(endpoints))
        endpoint_hash = digest(endpoint)
        local_addresses = {str(ipaddress.ip_address(address.address.split("%")[0]))
            for addresses in psutil.net_if_addrs().values() for address in addresses
            if address.family in (socket.AF_INET, socket.AF_INET6)}
        local_addresses.add(runtime.settings.private_ip)
        resolved = {str(ipaddress.ip_address(row[4][0].split("%")[0]))
                    for row in socket.getaddrinfo(endpoint[0], endpoint[1], type=socket.SOCK_STREAM)}
        if not resolved:
            raise ValueError("Unresolved metadata endpoint")
        if any(ipaddress.ip_address(address).is_loopback or address in local_addresses for address in resolved):
            blockers.append("Metadata database requires the installation-wide database guardian")
    except (OSError, ValueError, KeyError, TypeError):
        blockers.append("Metadata database identity cannot be proved")
    capacity = None
    try:
        image_ids = sorted({row["Image"] for row in rows.values()})
        image_rows = json.loads(runtime.run(["docker", "image", "inspect", *image_ids])) if image_ids else []
        image_bytes = sum(row["Size"] for row in image_rows)
        total_memory = psutil.virtual_memory().total
        memory_limits = [row.get("HostConfig", {}).get("Memory", 0) for row in rows.values()]
        cpu_limits = [row.get("HostConfig", {}).get("NanoCpus", 0) for row in rows.values()]
        capacity = {"cpu": float(os.cpu_count() or 1) if any(value <= 0 for value in cpu_limits) else sum(cpu_limits) / 1000000000,
                    "memory": total_memory if any(value <= 0 for value in memory_limits) else sum(memory_limits),
                    "disk": image_bytes * 3 + state_bytes * 3 + 2 * 1024**3}
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, StopIteration):
        blockers.append("Native control capacity could not be established")
    components = [{"role": role, "containerId": row["Id"], "imageId": row["Image"],
                   "running": row.get("State", {}).get("Running") is True,
                   "runtimeHash": digest({key: row.get(key) for key in ("Config", "HostConfig", "Mounts")})}
                  for role, row in sorted(rows.items())]
    result = {"installationId": identity, "runtimeId": identity,
              "composeHash": digest(raw), "fence": int((root / "fence").read_text()),
              "components": components, "configurationHash": config_hash,
              "stateFingerprint": state_fingerprint, "auxiliaryStateFingerprint": auxiliary_fingerprint,
              "metadataEndpointHash": endpoint_hash, "capacity": capacity,
              "blockers": sorted(set(blockers))}
    marker = root / "platform-handover.json"
    if marker.exists():
        owner = json.loads(private_file(marker))
        result["handover"] = {key: owner[key] for key in ("migrationId", "state") if key in owner}
    result["proofHash"] = digest(result)
    return result


def inventory(runtime):
    results, retired, blockers = [], [], []
    for path in sorted((runtime.root / "instances").glob("ctl-*")):
        try:
            if path.is_symlink() or not path.is_dir():
                raise ValueError("Unsafe runtime root")
            proof = installation(runtime, path.name)
            if (proof.get("handover", {}).get("state") == "retired"
                    and proof["components"] and not any(component["running"] for component in proof["components"])):
                rows = containers(runtime, path.name)
                if any(row.get("HostConfig", {}).get("RestartPolicy", {}).get("Name") != "no" for row in rows.values()):
                    raise ValueError("Retired control runtime can restart")
                retired.append(proof)
            else:
                results.append(proof)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            blockers.append("An installed control runtime has incomplete native evidence")
    return {"version": 1, "capability": "platform-installation-inventory-v1",
            "installations": results, "retiredInstallations": retired, "blockers": sorted(set(blockers))}
