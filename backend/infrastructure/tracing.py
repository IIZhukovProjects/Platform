"""Control-plane tracing configuration, resolved from the installed Platform project."""

import json
import logging
import os
from socket import gethostname
from time import monotonic, time

from sqlalchemy import and_, select

from agent.src.infrastructure.tracing import (
    TraceTarget,
    Tracing,
    install_process_runtime,
)

logger = logging.getLogger(__name__)


class PlatformTraceTargets:
    def __init__(self, store, *, enrich=False):
        self.store = store
        self.project_id = os.getenv("PLATFORM_TRACE_PROJECT_ID")
        self.enrich = enrich
        self.snapshot = (), ()
        self.refresh_at = 0

    def __call__(self):
        return self.export_context()[0]

    def export_context(self):
        if monotonic() < self.refresh_at:
            return self.snapshot
        self.refresh_at = monotonic() + 30
        try:
            snapshot = self._read()
        except Exception:
            logger.warning("Could not refresh platform trace destination")
        else:
            self.snapshot = snapshot
            self.refresh_at = monotonic() + (300 if snapshot[0] else 30)
        return self.snapshot

    def _project(self, connection):
        from platform_backend.modules.projects.repository import projects

        if not self.project_id:
            from platform_backend.modules.data.repository import bindings, resources

            candidates = connection.execute(
                select(bindings.c.project_id, resources.c.payload)
                .join(resources, bindings.c.resource_id == resources.c.id)
                .where(bindings.c.application_id.is_(None))
            )
            platform_projects = set()
            for identity, payload in candidates:
                resource = json.loads(payload)
                if resource.get("platformInternal") and resource.get("name") == "platform":
                    platform_projects.add(identity)
            if len(platform_projects) != 1:
                return None
            self.project_id = platform_projects.pop()
        return connection.execute(
            select(projects.c.id, projects.c.observability_zone_id).where(
                projects.c.id == self.project_id
            )
        ).first()

    def _resource_attributes(self, connection, project):
        """Attribute only an unambiguous production scope of this token's project."""
        from platform_backend.modules.observability.monitoring_repository import MonitoringRepository
        from platform_backend.modules.projects.repository import applications, environments

        # Optional attribution must not add an unbounded wait to target refresh.
        if connection.dialect.name == "postgresql":
            connection.exec_driver_sql("SET LOCAL lock_timeout = '250ms'")
            connection.exec_driver_sql("SET LOCAL statement_timeout = '1s'")
        config = MonitoringRepository(self.store).get(project.observability_zone_id, connection=connection)
        if not config or (config.zoneId, config.platformProjectId) != (project.observability_zone_id, project.id):
            return ()
        # Monitoring consumes the same catalog relation. Include apps without a
        # production environment when detecting ambiguity.
        query = select(applications.c.id, environments.c.id).select_from(
            applications.outerjoin(environments, and_(
                environments.c.application_id == applications.c.id, environments.c.kind == "prod",
            )),
        ).where(applications.c.project_id == project.id).limit(2)
        candidates = connection.execute(query).all()
        if len(candidates) != 1:
            return ()
        (app_id, environment_id), = candidates
        if environment_id is None:
            return ()
        return (
            ("platform.project.id", project.id),
            ("platform.application.id", app_id),
            ("platform.environment.id", environment_id),
            ("deployment.environment.name", "prod"),
        )

    def _read(self):
        from platform_backend.modules.observability.otlp_gateway import issue_token
        from platform_backend.modules.observability.repository import (
            INGEST_BUNDLE_VERSION,
            ZoneRepository,
            ingestion_port,
        )
        attributes = ()
        with self.store.engine.connect() as connection:
            project = self._project(connection)
            if not project or not project.observability_zone_id:
                return (), ()
            if self.enrich:
                try:
                    attributes = self._resource_attributes(connection, project)
                except Exception:
                    logger.warning("Could not resolve platform trace resource attributes")
        zones = ZoneRepository(self.store)
        rows = zones.deployment_records(project.observability_zone_id)
        endpoints = []
        for row in sorted(rows, key=lambda row: row["site"] != "primary"):
            job = self.store.get_job(row["job_id"])
            if zones.applied_version(row, job) >= INGEST_BUNDLE_VERSION:
                endpoints.append((row["mesh_ip"], ingestion_port(row["id"])))
        if not endpoints:
            return (), ()
        expires = int(time()) + 3600
        token = issue_token(
            bytes.fromhex(zones.signing_key(project.observability_zone_id)),
            project.id,
            expires,
        )
        targets = tuple(
            TraceTarget(host, port, token, expires) for host, port in endpoints
        )
        return targets, attributes


def create_tracing(store, service):
    enabled = os.getenv("PLATFORM_TRACING_ENABLED")
    if enabled is None and store.engine.dialect.name != "postgresql":
        return None
    if enabled is not None and enabled.lower() != "true":
        return None
    targets = PlatformTraceTargets(store, enrich=True)
    # The API and workers otherwise flush separate, often tiny requests once
    # per second. Full batches and provider shutdown still trigger a flush.
    return Tracing(service, targets, gethostname(), export_context=targets.export_context, batch_delay_ms=10_000)


def start_worker_tracing(store, service):
    runtime = create_tracing(store, service)
    if runtime:
        install_process_runtime(runtime)
    return runtime


def stop_worker_tracing(runtime):
    if runtime:
        runtime.close()
        install_process_runtime(None)
