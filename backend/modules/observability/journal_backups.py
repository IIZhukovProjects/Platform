"""Authorization and operation selection for offsite journal snapshots."""

import json
from contextlib import nullcontext

from platform_backend.common.errors import DomainError
from sqlalchemy import select

from .repository import INGEST_BUNDLE_VERSION, JOURNAL_BUNDLE_VERSION
from .reconcile import allows_host
from .recovery_staging import journal_maintenance_paused, lock_placement


class JournalBackups:
    def __init__(self, repository):
        self.repository = repository
        self.store = repository.store

    def site(self, zone_id, site):
        zone = self.repository.one(zone_id)
        minimum_version = (
            INGEST_BUNDLE_VERSION if zone.recovery else JOURNAL_BUNDLE_VERSION
        )
        for record in self.repository.deployment_records(zone_id):
            if record["site"] == site:
                job = self.store.get_job(record["job_id"])
                if (
                    job
                    and job["status"] == "succeeded"
                    and json.loads(job["result"]).get("bundleVersion", 0)
                    >= minimum_version
                ):
                    return zone, record
                break
        raise DomainError("conflict", "Source or restore site is not deployed")

    def backup(self, actor, zone_id, site, target, idem, *, include_history=False):
        actor.require("observability.zone.manage")
        record, payload = self.backup_request(zone_id, site, target)
        if include_history:
            payload["scope"] = "history"
        return self.enqueue(record, "observability.journal-backup", payload, idem)

    def backup_request(self, zone_id, site, target):
        zone, record = self.site(zone_id, site)
        if not allows_host(self.store, record['host_id']) or not allows_host(self.store, target.vpsId):
            raise DomainError('unavailable', 'Backup VPS is outside reconciliation scope')
        source = self.store.host(record["host_id"])
        if (
            not source
            or source["status"] != "ready"
            or source["mesh_ip"] != record["mesh_ip"]
        ):
            raise DomainError("conflict", "Backup source VPS is unavailable")
        placements = [zone.primary] + ([zone.recovery] if zone.recovery else [])
        if any(
            target.vpsId == placement.vpsId
            or target.failureDomain == placement.failureDomain
            for placement in placements
        ):
            raise DomainError(
                "invalid_input", "Backups require an independent VPS and failure domain"
            )
        host = self.store.host(target.vpsId)
        if not host or host["status"] != "ready" or not host["mesh_ip"]:
            raise DomainError("conflict", "Backup VPS must be ready on the mesh")
        return record, {"zoneId": zone_id, "site": site, "target": target.model_dump()}

    def restore(self, actor, zone_id, site, backup_id, idem, *, replace_history=False):
        actor.require("observability.zone.manage")
        _, record = self.site(zone_id, site)
        backup = self.backup_job(zone_id, backup_id)
        if backup["status"] != "succeeded":
            raise DomainError("conflict", "Backup has not completed")
        if not allows_host(self.store, json.loads(backup['result']).get('targetVpsId')):
            raise DomainError('unavailable', 'Backup VPS is outside reconciliation scope')
        payload = {"zoneId": zone_id, "site": site, "backupId": backup_id}
        if json.loads(backup["result"]).get("scope") == "history":
            if not replace_history:
                raise DomainError(
                    "conflict", "Historical restore requires replaceHistory"
                )
            payload["replaceHistory"] = True
        from .backup_schedule import BackupSchedules

        return BackupSchedules(self).register_restore(record, payload, idem)

    def enqueue(self, record, kind, payload, idem, connection=None):
        if not allows_host(self.store, record['host_id']):
            raise DomainError('unavailable', 'Observability VPS is outside reconciliation scope')
        try:
            with (nullcontext(connection) if connection is not None else self.store.engine.begin()) as current:
                if connection is None:
                    lock_placement(current)
                if journal_maintenance_paused(current, payload['zoneId']):
                    raise DomainError('conflict', 'Journal maintenance is held during storage-only recovery')
                job = self.store.enqueue(
                    record['host_id'], kind, payload, payload['zoneId'] + ':' + idem, connection=current,
                )
        except ValueError:
            raise DomainError(
                "conflict", "Idempotency key has different parameters"
            ) from None
        return {"operationId": job["id"], "status": job["status"]}

    def backup_job(self, zone_id, backup_id):
        job = self.store.get_job(backup_id)
        if (
            not job
            or job["kind"] != "observability.journal-backup"
            or json.loads(job["input"]).get("zoneId") != zone_id
        ):
            raise DomainError("not_found", "Journal backup not found")
        return job

    def status(self, actor, zone_id, backup_id):
        actor.require("observability.zone.read")
        job = self.backup_job(zone_id, backup_id)
        from .backup_schedule import copies

        result = json.loads(job["result"])
        with self.store.engine.connect() as connection:
            retired = connection.execute(
                select(copies.c.prune_id).where(copies.c.backup_id == backup_id)
            ).scalar_one_or_none()
        return {
            "availability": "expired"
            if retired is not None
            else "available"
            if job["status"] == "succeeded"
            else "unavailable",
            "operationId": job["id"],
            "status": job["status"],
            "scope": json.loads(job["input"]).get("scope", "journal"),
            "sizeBytes": result.get("sizeBytes"),
            "sha256": result.get("sha256"),
        }
