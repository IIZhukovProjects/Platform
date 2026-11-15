"""Control-plane tracing configuration, resolved from the installed Platform project."""

import json
import logging
import os
from socket import gethostname
from time import monotonic, time

from sqlalchemy import select

from agent.src.infrastructure.tracing import (
    TraceTarget,
    Tracing,
    install_process_runtime,
)

logger = logging.getLogger(__name__)


class PlatformTraceTargets:
    def __init__(self, store):
        self.store = store
        self.project_id = os.getenv("PLATFORM_TRACE_PROJECT_ID")
        self.targets = ()
        self.refresh_at = 0

    def __call__(self):
        if monotonic() < self.refresh_at:
            return self.targets
        self.refresh_at = monotonic() + 30
        try:
            targets = self._read()
        except Exception:
            logger.warning("Could not refresh platform trace destination")
        else:
            self.targets = targets
            self.refresh_at = monotonic() + (300 if targets else 30)
        return self.targets

    def _read(self):
        from platform_backend.modules.observability.otlp_gateway import issue_token
        from platform_backend.modules.observability.repository import (
            INGEST_BUNDLE_VERSION,
            ZoneRepository,
            ingestion_port,
        )
        from platform_backend.modules.projects.repository import projects

        with self.store.engine.connect() as conn:
            if not self.project_id:
                from platform_backend.modules.data.repository import bindings, resources

                candidates = conn.execute(
                    select(bindings.c.project_id, resources.c.payload)
                    .join(resources, bindings.c.resource_id == resources.c.id)
                    .where(bindings.c.application_id.is_(None))
                )
                platform_projects = set()
                for identity, payload in candidates:
                    resource = json.loads(payload)
                    if (
                        resource.get("platformInternal")
                        and resource.get("name") == "platform"
                    ):
                        platform_projects.add(identity)
                if len(platform_projects) != 1:
                    return ()
                self.project_id = platform_projects.pop()
            project = conn.execute(
                select(projects.c.id, projects.c.observability_zone_id).where(
                    projects.c.id == self.project_id
                )
            ).first()
        if not project or not project.observability_zone_id:
            return ()
        zones = ZoneRepository(self.store)
        rows = zones.deployment_records(project.observability_zone_id)
        endpoints = []
        for row in sorted(rows, key=lambda row: row["site"] != "primary"):
            job = self.store.get_job(row["job_id"])
            if zones.applied_version(row, job) >= INGEST_BUNDLE_VERSION:
                endpoints.append((row["mesh_ip"], ingestion_port(row["id"])))
        if not endpoints:
            return ()
        expires = int(time()) + 3600
        token = issue_token(
            bytes.fromhex(zones.signing_key(project.observability_zone_id)),
            project.id,
            expires,
        )
        return tuple(
            TraceTarget(host, port, token, expires) for host, port in endpoints
        )


def create_tracing(store, service):
    enabled = os.getenv("PLATFORM_TRACING_ENABLED")
    if enabled is None and store.engine.dialect.name != "postgresql":
        return None
    if enabled is not None and enabled.lower() != "true":
        return None
    targets = PlatformTraceTargets(store)
    return Tracing(service, targets, gethostname())


def start_worker_tracing(store, service):
    runtime = create_tracing(store, service)
    if runtime:
        install_process_runtime(runtime)
    return runtime


def stop_worker_tracing(runtime):
    if runtime:
        runtime.close()
        install_process_runtime(None)
