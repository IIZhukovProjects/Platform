"""Operator configuration for standard Prometheus/Alertmanager monitoring."""

import re
from platform_backend.modules.vps.service import active_host, audit
from platform_backend.modules.projects.repository import ProjectRepository
from .repository import MonitoringRepository


class MonitoringService:
    def __init__(self, zones):
        self.zones = zones
        self.store = zones.store
        self.repository = MonitoringRepository(self.store)

    def get(self, actor, zone):
        actor.require("observability.zone.read")
        self.zones.one(zone)
        return self.repository.get(zone)

    def configure(self, actor, zone, host, project, revision, token, chat, api_hosts=()):
        actor.require("observability.zone.manage")
        actor.require("observability.alerts.channels.manage")
        self.zones.one(zone)
        active_host(self.store, host)
        for ident in api_hosts:
            active_host(self.store, ident)
        if project:
            ProjectRepository(self.store.engine).one("projects", project)
        result = self.repository.save(zone, host, project, revision, token, chat, api_hosts)
        audit(self.store, host, "observability.monitoring.configure", actor=actor.user_id,
              details={"zoneId": zone, "generation": result.generation})
        return result

    def disable(self, actor, zone, revision):
        actor.require("observability.zone.manage")
        actor.require("observability.alerts.channels.manage")
        result = self.repository.disable(zone, revision)
        audit(self.store, result.vpsId, "observability.monitoring.disable", actor=actor.user_id,
              details={"zoneId": zone, "generation": result.generation})
        return result

    def reconcile(self, actor, zone, revision):
        actor.require("observability.zone.manage")
        actor.require("observability.alerts.channels.manage")
        result = self.repository.reconcile(zone, revision)
        audit(self.store, result.vpsId, "observability.monitoring.reconcile", actor=actor.user_id,
              details={"zoneId": zone, "generation": result.generation})
        return result
