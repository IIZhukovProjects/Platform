"""Bounded read-only resource estimate for an existing observability root."""

import json
import re
import stat

from .site_transfer import MAX_BYTES, MAX_MEMBERS, volume_names


def memory_bytes(value):
    match = re.fullmatch(r"([0-9]+)([kmg]?)", str(value).lower())
    if not match:
        raise ValueError("Unknown observability memory limit")
    return int(match[1]) * {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[match[2]]


def footprint(root):
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Unsafe observability root")
    config = root / "compose.json"
    if config.is_symlink() or config.stat().st_size > 8 * 1024**2:
        raise ValueError("Unsafe observability configuration")
    services = json.loads(config.read_text())["services"]
    if not services or not any(
        name in services
        for name in (
            "grafana",
            "alertmanager",
            "metrics",
            "host-collector",
            "collector",
            "alloy",
        )
    ):
        raise ValueError("Unknown observability profile")
    memory = sum(memory_bytes(service["mem_limit"]) for service in services.values())
    cpu = sum(float(service.get("cpus", 0.25)) for service in services.values())
    if memory <= 0 or not 0 < cpu < 10000:
        raise ValueError("Invalid observability resource reservation")
    size = count = 0
    for name in volume_names(root):
        for path in (root / name).rglob("*"):
            info = path.lstat()
            count += 1
            if (
                not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                or path.is_symlink()
            ):
                raise ValueError("Unsafe observability storage entry")
            if stat.S_ISREG(info.st_mode):
                size += info.st_size
            if size > MAX_BYTES or count > MAX_MEMBERS:
                raise ValueError("Observability storage exceeds transfer bounds")
    return {
        "currentFence": current_fence(root),
        "cpu": cpu,
        "memory": memory,
        "dataBytes": size,
        "disk": max(1024**3, size * 3 + 1024**3),
        "estimate": True,
        "entries": count,
        "embeddedCollectorPresent": "host-collector" in services,
    }


def current_fence(root):
    if root.is_symlink():
        raise ValueError("Unsafe observability root")
    path = root / "fence"
    if path.is_symlink():
        raise ValueError("Unsafe observability fence")
    if not path.exists():
        return 0
    if not path.is_file() or path.stat().st_size > 32:
        raise ValueError("Invalid observability fence")
    value = path.read_text()
    if not re.fullmatch(r"[0-9]{1,19}", value) or not 0 <= int(value) < 2**63:
        raise ValueError("Invalid observability fence")
    return int(value)
