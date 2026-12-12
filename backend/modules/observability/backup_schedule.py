"""Persisted schedules for independent journal backups."""

import json
import time
from datetime import UTC, datetime

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata
from platform_backend.modules.vps.repository import jobs
from sqlalchemy import Column, Float, ForeignKey, String, Table, insert, select, update

from .models import ZonePlacement
from .repository import zones
from .recovery_staging import journal_maintenance_paused, lock_placement

schedules = Table(
    "observability_backup_schedules",
    metadata,
    Column("zone_id", ForeignKey(zones.c.id), primary_key=True),
    Column("site", String, nullable=False),
    Column("target", String, nullable=False),
    Column("next_at", Float),
    Column("job_id", String),
    Column("last_success_id", String),
    Column("error", String),
)


copies = Table(
    "observability_scheduled_copies",
    metadata,
    Column("backup_id", ForeignKey(jobs.c.id), primary_key=True),
    Column("zone_id", ForeignKey(zones.c.id), nullable=False, index=True),
    Column("captured_at", Float, nullable=False),
    Column("prune_id", ForeignKey(jobs.c.id)),
)
pins = Table(
    "observability_backup_restore_pins",
    metadata,
    Column("restore_id", ForeignKey(jobs.c.id), primary_key=True),
    Column("backup_id", ForeignKey(jobs.c.id), nullable=False, index=True),
)
ACTIVE = ("queued", "running", "cancel_requested")


def as_timestamp(value):
    return datetime.fromtimestamp(value, UTC) if value is not None else None


class BackupSchedules:
    def __init__(self, backups):
        self.backups = backups
        self.store = backups.store

    def locked(self, connection, zone_id, *, locked_placement=False):
        if self.store.engine.dialect.name == "sqlite" and not locked_placement:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        zone_query = select(zones.c.id).where(zones.c.id == zone_id)
        if self.store.engine.dialect.name == "postgresql":
            zone_query = zone_query.with_for_update()
        if connection.execute(zone_query).scalar_one_or_none() is None:
            raise DomainError("not_found", "Observability zone not found")
        query = select(schedules).where(schedules.c.zone_id == zone_id)
        return connection.execute(query).mappings().one_or_none()

    def configure(self, actor, zone_id, site, target, enabled):
        actor.require("observability.zone.manage")
        if enabled:
            self.backups.backup_request(zone_id, site, target)
        with self.store.engine.begin() as connection:
            previous = self.locked(connection, zone_id)
            target_json = target.model_dump_json()
            values = {
                "site": site,
                "target": target_json,
                "next_at": time.time() if enabled else None,
                "error": None,
            }
            if previous is None:
                connection.execute(insert(schedules).values(zone_id=zone_id, **values))
            else:
                if previous["target"] != target_json:
                    values["last_success_id"] = None
                connection.execute(
                    update(schedules)
                    .where(schedules.c.zone_id == zone_id)
                    .values(**values)
                )
        return self.status(actor, zone_id)

    def status(self, actor, zone_id, *, now=None):
        actor.require("observability.zone.read")
        self.backups.repository.one(zone_id)
        with self.store.engine.connect() as connection:
            row = (
                connection.execute(
                    select(schedules).where(schedules.c.zone_id == zone_id)
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        current = self.store.get_job(row["job_id"]) if row["job_id"] else None
        previous = (
            self.store.get_job(row["last_success_id"])
            if row["last_success_id"]
            else None
        )
        if current and current["status"] == "succeeded":
            previous_request = json.loads(current["input"])
            if previous_request["target"] == json.loads(row["target"]):
                previous = current
        captured = (
            json.loads(previous["result"]).get("snapshotStartedAt")
            if previous
            else None
        )
        now = time.time() if now is None else now
        age = max(0, now - captured) if captured is not None else None
        return {
            "enabled": row["next_at"] is not None,
            "site": row["site"],
            "target": json.loads(row["target"]),
            "nextAttemptAt": as_timestamp(row["next_at"]),
            "operationId": row["job_id"],
            "operationStatus": current["status"] if current else None,
            "lastSuccessId": previous["id"] if captured is not None else None,
            "lastSnapshotAt": as_timestamp(captured),
            "ageSeconds": int(age) if age is not None else None,
            "freshness": "unknown"
            if age is None
            else "fresh"
            if age <= 300
            else "stale",
            "lastSchedulingError": row["error"],
        }

    def register_restore(self, record, payload, idem):
        with self.store.engine.begin() as connection:
            lock_placement(connection)
            self.locked(connection, payload["zoneId"], locked_placement=True)
            retired = connection.execute(
                select(copies.c.prune_id).where(
                    copies.c.backup_id == payload["backupId"]
                )
            ).scalar_one_or_none()
            if retired is not None:
                raise DomainError("conflict", "Scheduled backup expired")
            result = self.backups.enqueue(
                record, "observability.journal-restore", payload, idem, connection
            )
            restore_id = result["operationId"]
            existing = connection.execute(
                select(pins.c.restore_id).where(pins.c.restore_id == restore_id)
            ).scalar_one_or_none()
            if existing is None:
                connection.execute(
                    insert(pins).values(
                        restore_id=restore_id, backup_id=payload["backupId"]
                    )
                )
            return result

    def retain(self, connection, zone_id, previous):
        existing = connection.execute(
            select(copies.c.backup_id).where(copies.c.backup_id == previous["id"])
        ).scalar_one_or_none()
        captured = json.loads(previous["result"]).get("snapshotStartedAt")
        if existing is None and captured is not None:
            connection.execute(
                insert(copies).values(
                    backup_id=previous["id"], zone_id=zone_id, captured_at=captured
                )
            )
        ledger = list(
            connection.execute(
                select(copies.c.backup_id)
                .where(copies.c.zone_id == zone_id, copies.c.prune_id.is_(None))
                .order_by(copies.c.captured_at.desc(), copies.c.backup_id)
            ).scalars()
        )
        for backup_id in ledger[3:]:
            active_restore = connection.execute(
                select(pins.c.restore_id)
                .join(jobs, jobs.c.id == pins.c.restore_id)
                .where(pins.c.backup_id == backup_id, jobs.c.status.in_(ACTIVE))
                .limit(1)
            ).first()
            if active_restore:
                continue
            expired = self.store.get_job(backup_id)
            archive = json.loads(expired["result"])
            from .reconcile import allows_host
            if not allows_host(self.store, archive['targetVpsId']):
                continue
            prune = self.store.enqueue(
                archive["targetVpsId"],
                "observability.journal-prune",
                {"zoneId": zone_id, "artifactId": archive["artifactId"]},
                "prune:" + backup_id,
                connection=connection,
            )
            connection.execute(
                update(copies)
                .where(copies.c.backup_id == backup_id)
                .values(prune_id=prune["id"])
            )

    def tick(self, *, now=None):
        from .reconcile import reconcile_disabled
        if reconcile_disabled(self.store):
            return
        now = time.time() if now is None else now
        with self.store.engine.connect() as connection:
            due = list(
                connection.execute(
                    select(schedules.c.zone_id)
                    .where(schedules.c.next_at <= now)
                    .order_by(schedules.c.next_at)
                    .limit(50)
                ).scalars()
            )
        for zone_id in due:
            with self.store.engine.begin() as connection:
                lock_placement(connection)
                row = self.locked(connection, zone_id, locked_placement=True)
                if (row is None or row["next_at"] is None or row["next_at"] > now
                        or journal_maintenance_paused(connection, zone_id)):
                    continue
                previous = self.store.get_job(row["job_id"]) if row["job_id"] else None
                values = self.advance(connection, row, previous, now)
                connection.execute(
                    update(schedules)
                    .where(schedules.c.zone_id == zone_id)
                    .values(**values)
                )

    def advance(self, connection, row, previous, now):
        if previous and previous["status"] in ACTIVE:
            return {"next_at": now + 15}
        values = {"next_at": now + 120, "error": None}
        target = ZonePlacement.model_validate_json(row["target"])
        if previous and previous["status"] == "succeeded":
            self.retain(connection, row["zone_id"], previous)
            payload = json.loads(previous["input"])
            if payload["target"] == target.model_dump():
                values["last_success_id"] = previous["id"]
        preferred = row["site"]
        other = "recovery" if preferred == "primary" else "primary"
        if previous and previous["status"] != "succeeded":
            last_site = json.loads(previous["input"])["site"]
            if last_site == preferred:
                preferred, other = other, preferred
        for site in (preferred, other):
            try:
                record, payload = self.backups.backup_request(
                    row["zone_id"], site, target
                )
                break
            except DomainError as exc:
                error = exc.code
        else:
            return {**values, "error": error, "next_at": now + 30}
        payload["scheduled"] = True
        job = self.store.enqueue(
            record["host_id"],
            "observability.journal-backup",
            payload,
            f"schedule:{row['zone_id']}:{row['next_at']}",
            connection=connection,
        )
        return {**values, "job_id": job["id"]}
