"""Conservative native retirement proof for never-populated stopped collectors.

Running or populated OTel/Alloy queues require replay/drain support; a stopped
container alone is never evidence that accepted telemetry was delivered.
"""

import json

from .site_transfer import stopped, volume_names

COLLECTOR_SERVICES = frozenset(
    {"host-collector", "collector", "metrics", "logs", "alloy"}
)
COLLECTOR_VOLUMES = frozenset(
    {"volume-host-collector", "volume-metrics", "volume-logs"}
)


def retire(runtime, root, action, payload):
    if payload:
        raise ValueError("Collector retirement takes no caller-selected paths")
    services = set(json.loads((root / "compose.json").read_text()).get("services", {}))
    if not services or not services <= COLLECTOR_SERVICES:
        raise ValueError("Not a standalone collector profile")
    stopped(runtime, root)
    volumes = volume_names(root)
    if not set(volumes) <= COLLECTOR_VOLUMES:
        raise ValueError("Unknown collector queue storage")
    # Any DB/WAL/cursor, including a zero-byte file or an empty nested directory,
    # is unresolved state. Do not equate directory size or file mtime with queue
    # emptiness. This profile covers an idle, never-populated gateway only.
    if any(any((root / name).iterdir()) for name in volumes):
        raise ValueError(
            "Collector WAL/cursors require verified replay before retirement"
        )
    return {
        "drained": True,
        "stopped": True,
        "proof": "stopped-empty-v1",
        "otelQueueEmpty": True,
        "alloyWalEmpty": True,
    }
