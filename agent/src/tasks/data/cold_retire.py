"""Retire only approved stopped source containers; never touch volumes/images."""

import json
import re

from .cold_archive import durable_json


def perform(runtime, root, action, payload):
    expected = payload["containers"]
    if (
        not isinstance(expected, list)
        or not 1 <= len(expected) <= 16
        or any(
            set(item) != {"id", "image"}
            or not re.fullmatch(r"[a-f0-9]{64}", item["id"])
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", item["image"])
            for item in expected
        )
        or len({item["id"] for item in expected}) != len(expected)
    ):
        raise ValueError("Invalid source retirement proof")
    expected = sorted(expected, key=lambda item: item["id"])
    marker = root / "cold-retire.json"
    prior = json.loads(marker.read_text()) if marker.is_file() else None
    if prior and prior.get("containers") != expected:
        raise ValueError("Source retirement belongs to another proof")
    observability = action == "retire-observability-source"
    selection = (
        "label=com.docker.compose.project=pd-" + root.name
        if observability
        else "label=platform.data.instance=" + root.name
    )
    current = (
        runtime.run(["docker", "ps", "-aq", "--no-trunc", "--filter", selection])
        .decode()
        .split()
    )
    approved = {item["id"] for item in expected}
    if any(identity not in approved for identity in current):
        raise ValueError("Source has replacement or foreign containers")
    if set(current) != approved and prior is None:
        raise ValueError("Source containers disappeared without a retirement intent")
    rows = json.loads(runtime.run(["docker", "inspect", *current])) if current else []
    if {row["Id"] for row in rows} != set(current):
        raise ValueError("Incomplete source retirement observation")
    images = {item["id"]: item["image"] for item in expected}
    declared = (
        set(json.loads((root / "compose.json").read_text())["services"])
        if observability
        else set()
    )
    for row in rows:
        labels = row.get("Config", {}).get("Labels", {})
        owned = (
            (
                labels.get("com.docker.compose.project") == "pd-" + root.name
                and labels.get("com.docker.compose.project.config_files")
                == str(root / "compose.json")
                and labels.get("com.docker.compose.service") in declared
            )
            if observability
            else labels.get("platform.data.instance") == root.name
        )
        state = row.get("State", {})
        if (
            row["Image"] != images[row["Id"]]
            or not owned
            or state.get("Running") is not False
            or state.get("Restarting") is not False
            or state.get("Status") not in ("exited", "created")
        ):
            raise ValueError("Source retirement proof changed or source is running")
    if prior is None:
        durable_json(marker, {"containers": expected, "removed": []})
    removed = sorted(approved - set(current))
    for identity in sorted(current):
        # No --force/-v, no image operation, no compose down: a concurrent start
        # fails safely and every retained bind mount/image remains untouched.
        runtime.run(["docker", "rm", identity])
        removed.append(identity)
        durable_json(marker, {"containers": expected, "removed": sorted(removed)})
    durable_json(
        marker, {"containers": expected, "removed": sorted(approved), "complete": True}
    )
    return {
        "retired": True,
        "containers": sorted(approved),
        "dataRetained": True,
        "imagesRetained": True,
        "archivesRetained": True,
    }
