"""Manage a VPS collector with generation-fenced desired state."""

from platform_backend.modules.vps.service import active_host

from .models import HostCollector
from .repository import INGEST_BUNDLE_VERSION, CollectorRepository, ZoneRepository


def ensure_default_collector(store, host_id):
    zones = ZoneRepository(store)
    zone = next(
        (zone for zone in zones.list() if zone.name == store.config.grafana_zone_name),
        None,
    )
    if zone is None:
        return
    for site in zones.deployment_records(zone.id):
        operation = store.get_job(site["job_id"])
        if zones.applied_version(site, operation) >= INGEST_BUNDLE_VERSION:
            CollectorRepository(store).ensure_enabled(zone.id, host_id)
            return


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
        actor.require("observability.zone.read")
        self.zones.one(zone_id)
        return [self.present(row) for row in self.repository.list(zone_id)]

    def present(self, row):
        job = self.store.get_job(row["job_id"])
        from .host_relay_repository import HostRelayRepository
        from datetime import UTC, datetime
        relay = HostRelayRepository(self.store).status(row['host_id'])
        return HostCollector(
            vpsId=row["host_id"],
            zoneId=row["zone_id"],
            generation=row["generation"],
            enabled=bool(row["enabled"]),
            operationId=row["job_id"],
            status=job["status"] if job else "needs_attention",
            collectionTransport='icmp' if relay and relay['active'] else 'wireguard',
            lastSampleAt=datetime.fromtimestamp(relay['observed_at'], UTC) if relay and relay['observed_at'] else None,
            relayError=relay['last_error'] if relay else None,
        )
