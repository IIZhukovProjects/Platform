"""Synthetic backup completion over the real observability API and scheduler."""

import hashlib
import json
import time

from platform_backend.modules.observability.repository import ZoneRepository
from platform_backend.modules.observability.service import (
    BackupSchedules,
    JournalBackups,
)


def install(runtime):
    runtime.observability_backups = BackupSchedules(
        JournalBackups(ZoneRepository(runtime.store))
    )

    def backup(job):
        request = json.loads(job["input"])
        artifact = "oj_" + job["id"] + "_" + str(job["fence"])
        return {
            "artifactId": artifact,
            "targetVpsId": request["target"]["vpsId"],
            "chunks": [],
            "sizeBytes": 4096 if request.get("scope") == "history" else 1024,
            "snapshotStartedAt": time.time(),
            "scope": request.get("scope", "journal"),
            "sha256": hashlib.sha256(artifact.encode()).hexdigest(),
            "synthetic": True,
        }

    def restore(job):
        request = json.loads(job["input"])
        archived = json.loads(runtime.store.get_job(request["backupId"])["result"])
        if archived["scope"] == "history":
            return {
                "restored": True,
                "previousVolumes": "history-previous-mock",
                "synthetic": True,
            }
        return {"receiptsAdded": 3, "synthetic": True}

    runtime.handlers.update(
        {
            "observability.journal-backup": backup,
            "observability.journal-restore": restore,
            "observability.journal-prune": lambda _: {
                "removed": True,
                "synthetic": True,
            },
        }
    )
