"""Manage a VPS collector with generation-fenced desired state."""

from platform_backend.modules.vps.service import active_host

from .models import HostCollector


class CollectorService:
    def __init__(self, repository, zones):
        self.repository = repository
        self.zones = zones
        self.store = repository.store

    def configure(self, actor, zone_id, host_id, enabled, revision):
        actor.require("observability.zone.manage")
        self.zones.one(zone_id)
        active_host(self.store, host_id)
        row = self.repository.configure(
            zone_id, host_id, enabled, revision, actor.user_id
        )
        return self.present(row)

    def list(self, actor, zone_id):
        actor.require("observability.zone.manage")
        self.zones.one(zone_id)
        return [self.present(row) for row in self.repository.list(zone_id)]

    def present(self, row):
        job = self.store.get_job(row["job_id"])
        return HostCollector(
            vpsId=row["host_id"],
            zoneId=row["zone_id"],
            generation=row["generation"],
            enabled=bool(row["enabled"]),
            operationId=row["job_id"],
            status=job["status"] if job else "needs_attention",
        )
