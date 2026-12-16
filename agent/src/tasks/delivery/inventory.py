"""Bounded ownership inventory without workload environment or inspect bodies."""

import json
import re
import sqlite3
from contextlib import closing

MAX_INSTANCES = 1024
FORMAT = (
    '{"containerId":{{json .Id}},"name":{{json .Name}},'
    '"imageId":{{json .Image}},"running":{{json .State.Running}},'
    '"id":{{json (index .Config.Labels "platform.delivery.instance")}}}'
)


def inventory(runtime):
    output = runtime.run(
        [
            "docker",
            "ps",
            "--all",
            "--no-trunc",
            "--quiet",
            "--filter",
            "label=platform.delivery.instance",
        ],
        timeout=10,
    )
    identities = output.decode().split()
    if (
        len(identities) > MAX_INSTANCES
        or any(not re.fullmatch(r"[a-f0-9]{64}", identity) for identity in identities)
        or len(set(identities)) != len(identities)
    ):
        raise ValueError("Invalid delivery inventory")
    instances = []
    if identities:
        output = runtime.run(
            ["docker", "inspect", "--format", FORMAT, *identities], timeout=15
        )
        if len(output) > MAX_INSTANCES * 1024:
            raise ValueError("Delivery inventory exceeds size limit")
        instances = [json.loads(line) for line in output.decode().splitlines()]
        if len(instances) != len(identities):
            raise ValueError("Incomplete delivery inventory")
        for item in instances:
            if (
                not isinstance(item, dict)
                or set(item) != {"id", "containerId", "imageId", "running", "name"}
                or not isinstance(item["id"], str)
                or not re.fullmatch(r"(?:di_|delivery_)[a-f0-9]{32}", item["id"])
                or item["containerId"] not in identities
                or not isinstance(item["imageId"], str)
                or not re.fullmatch(r"sha256:[a-f0-9]{64}", item["imageId"])
                or item["name"] != "/platform-" + item["id"]
                or type(item["running"]) is not bool
            ):
                raise ValueError("Delivery inventory ownership differs")
        if {item["containerId"] for item in instances} != set(identities):
            raise ValueError("Delivery inventory identities differ")
    legacy_count = 0
    path = runtime.settings.state_dir / "commands.sqlite3"
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='projects'"
            ).fetchone():
                legacy_count = db.execute("SELECT count(*) FROM projects").fetchone()[0]
    return {
        "version": 1,
        "instances": sorted(instances, key=lambda item: item["containerId"]),
        "legacyProjectCount": legacy_count,
    }
