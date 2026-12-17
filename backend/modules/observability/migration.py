"""Read-only evacuation inventory and lossless transfer requirements.

This is not a placement writer. Ordinary deployment cannot restore local history
or SQLite journals. A coordinator must obtain native, fenced snapshot receipts
before it can introduce a future migration executor.
"""

import json
from sqlalchemy import select

from .repository import collectors, deployments, zones
from .monitoring_repository import monitoring

SITE_DIRECTORIES = (
    "volume-grafana",
    "volume-prometheus",
    "volume-loki",
    "volume-tempo",
    "volume-mimir",
    "volume-otlp-journal",
    "volume-host-collector",
)
MONITORING_DIRECTORIES = ("volume-prometheus", "volume-alertmanager")


def host_consumers(connection, host_id):
    """Include configured AND deployed placements, including disabled collectors.

    Disabled collectors still retain a WAL; failed/moving deployments still own
    native directories. Never decrypt credentials or project signing keys here.
    Caller supplies its existing transaction to obtain a consistent inventory.
    """
    result = []
    for row in connection.execute(select(zones.c.id, zones.c.payload)).mappings():
        zone = json.loads(row["payload"])
        for site in ("primary", "recovery"):
            placement = zone.get(site)
            if placement and placement.get("vpsId") == host_id:
                result.append({
                    "kind": "observability-placement",
                    "id": row["id"] + ":" + site,
                    "zoneId": row["id"],
                    "site": site,
                    "revision": zone.get("revision", 1),
                })
    for row in connection.execute(select(deployments).where(
        deployments.c.host_id == host_id
    )).mappings():
        result.append({
            "kind": "observability-site",
            "id": str(row["id"]),
            "zoneId": row["zone_id"],
            "site": row["site"],
            "generation": row["generation"],
        })
    for row in connection.execute(select(collectors).where(
        collectors.c.host_id == host_id
    )).mappings():
        result.append({
            "kind": "observability-collector",
            "id": host_id,
            "zoneId": row["zone_id"],
            "generation": row["generation"],
            "enabled": bool(row["enabled"]),
        })
    for row in connection.execute(select(monitoring.c.zone_id, monitoring.c.payload)).mappings():
        config = json.loads(row["payload"])
        if config.get("vpsId") == host_id:
            result.append({
                "kind": "observability-evaluator",
                "id": row["zone_id"],
                "zoneId": row["zone_id"],
                "revision": config.get("revision", 1),
            })
    return sorted(result, key=lambda item: (item["kind"], item["id"]))


def transfer_requirements(consumer):
    """Explicit hard blocker until a lossless native transfer provider exists.

    Do not infer this capability from generic Compose apply, backup journals, or
    an agent version. Those operations do not preserve all zone state together.
    """
    directories = (MONITORING_DIRECTORIES if consumer["kind"] == "observability-evaluator"
                   else ("volume-host-collector",) if consumer["kind"] == "observability-collector"
                   else SITE_DIRECTORIES)
    return {
        "method": "offline-verified-snapshot",
        "directories": list(directories),
        "preserveHistory": True,
        "preserveQueues": True,
        "blockers": [
            "Lossless observability migration requires a fenced native snapshot/restore provider; ordinary redeploy would lose local state."
        ],
    }
