"""Observability zone placement and exclusive project assignment."""

import json
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address
from urllib.parse import quote
from uuid import uuid4

from platform_backend.common.errors import DomainError

from .dns import published_site_name
from .models import (
    ObservabilityRuntime,
    ObservabilityZone,
    ProjectObservabilityZone,
    ZoneDeployment,
)
from .otlp_gateway import issue_token
from .repository import INGEST_BUNDLE_VERSION, grafana_port, ingestion_port
from . import recovery_staging


def project_export_settings(project_id):
    """Standard SDK settings for selected projects at the next workload start."""
    import os
    import re

    selected = os.getenv("PLATFORM_OTEL_BATCH_PROJECTS", "").split(",")
    if not re.fullmatch(r"prj_[0-9a-f]{32}", project_id) or project_id not in selected:
        return {}
    # Do not head-sample. At the root we cannot yet know duration, failures
    # or the outcome of another service's child span.
    return {
        "OTEL_METRIC_EXPORT_INTERVAL": "60000",
        "OTEL_BSP_SCHEDULE_DELAY": "10000",
        "OTEL_BLRP_SCHEDULE_DELAY": "10000",
        "OTEL_BSP_MAX_EXPORT_BATCH_SIZE": "128",
        "OTEL_BLRP_MAX_EXPORT_BATCH_SIZE": "128",
    }


class ZoneService:
    def __init__(self, repository, projects, host_lookup, job_lookup, decrypt):
        self.repository = repository
        self.projects = projects
        self.host_lookup = host_lookup
        self.job_lookup = job_lookup
        self.decrypt = decrypt

    def create(self, actor, name, primary, recovery, ingestion_mode='two-receipt'):
        actor.require("observability.zone.manage")
        if recovery and (
            primary.vpsId == recovery.vpsId
            or primary.failureDomain == recovery.failureDomain
        ):
            raise DomainError(
                "invalid_input", "Recovery requires a different VPS and failure domain"
            )
        return self.repository.create(
            ObservabilityZone(
                id="obs_" + uuid4().hex,
                name=name,
                primary=primary,
                recovery=recovery,
                ingestionMode=ingestion_mode,
                status="pending",
                createdAt=datetime.now(UTC),
            ),
            self._placements(primary, recovery),
        )

    def _recovery_placements(self, zone, recovery):
        if (zone.primary.vpsId == recovery.vpsId
                or zone.primary.failureDomain == recovery.failureDomain):
            raise DomainError('invalid_input', 'Recovery requires a different VPS and failure domain')
        return self._placements(zone.primary, recovery)

    def prepare_recovery_hold(self, actor, zone_id, recovery, expected):
        recovery_staging.require_operator(actor)
        zone = self.repository.one(zone_id)
        self._recovery_placements(zone, recovery)
        return self.repository.prepare_recovery_hold(zone_id, recovery, expected, actor)

    def recovery_hold(self, actor, zone_id):
        recovery_staging.require_operator(actor)
        self.repository.one(zone_id)
        return self.repository.recovery_hold(zone_id)

    def cancel_recovery_hold(self, actor, zone_id, hold_id, expected):
        recovery_staging.require_operator(actor)
        return self.repository.cancel_recovery_hold(zone_id, hold_id, expected, actor)

    def request_recovery_inspect(self, actor, zone_id, hold_id, request):
        recovery_staging.require_operator(actor)
        return self.repository.request_recovery_inspect(zone_id, hold_id, request, actor)

    def resume_recovery_inspect(self, actor, zone_id, hold_id, request):
        recovery_staging.require_operator(actor)
        return self.repository.resume_recovery_inspect(zone_id, hold_id, request, actor)

    def configure(self, actor, zone_id, recovery, ingestion_mode, expected, *, storage_recovery_only=False,
                  recovery_hold_id=None, monitoring_proofs=()):
        actor.require('observability.zone.manage')
        if storage_recovery_only:
            recovery_staging.require_operator(actor)
        zone = self.repository.one(zone_id)
        placements = self._recovery_placements(zone, recovery)
        if recovery_hold_id is not None:
            if not storage_recovery_only or ingestion_mode != 'available-site':
                raise DomainError('invalid_input', 'A recovery hold may activate only storage-only available-site recovery')
            return self.repository.configure_with_recovery_proof(
                zone_id, recovery, expected, placements, recovery_hold_id, monitoring_proofs, actor,
            )
        return self.repository.configure(
            zone_id, recovery, ingestion_mode, expected, placements,
            storage_recovery_only=storage_recovery_only,
        )

    def _placements(self, primary, recovery):
        hosts = {}
        for site, placement in (("primary", primary), ("recovery", recovery)):
            if placement is None:
                continue
            host = self.host_lookup(placement.vpsId)
            if host is None:
                raise DomainError("not_found", "Placement VPS not found")
            if host["status"] != "ready" or not host["mesh_ip"]:
                raise DomainError("conflict", "Placement VPS must be ready on the mesh")
            try:
                address = IPv4Address(host["mesh_ip"])
            except ValueError:
                raise DomainError(
                    "conflict", "Placement VPS has an invalid mesh IP"
                ) from None
            if (
                not address.is_private
                or address.is_loopback
                or address.is_link_local
                or address.is_unspecified
            ):
                raise DomainError(
                    "conflict", "Placement VPS must have a private mesh IP"
                )
            hosts[site] = host
        return hosts

    def deploy(self, actor, zone_id):
        actor.require("observability.zone.manage")
        zone = self.repository.one(zone_id)
        if not self.repository.deployment_records(zone_id):
            self.repository.ensure_deployments(
                zone_id, self._placements(zone.primary, zone.recovery)
            )
        return self.deployments(actor, zone_id)

    def retry(self, actor, zone_id, site, *, expected_generation=None, advance_beyond_fence=None):
        self.retry_operation(actor, zone_id, site, expected_generation=expected_generation,
            advance_beyond_fence=advance_beyond_fence)
        return self.deployments(actor, zone_id)

    def retry_operation(self, actor, zone_id, site, *, expected_generation=None, advance_beyond_fence=None):
        """Return this mutation's job ID, independent of later deployment reads."""
        actor.require("observability.zone.manage")
        owner = None
        if advance_beyond_fence is not None:
            actor.require('vps.command')  # Empty project scope deliberately requires a global grant.
            if actor.session_id:
                owner = actor
            elif not (actor.admin and actor.user_id == 'service:control' and actor.session_id is None):
                raise DomainError('forbidden', 'Operator fence retry requires a human session or trusted control service')
        return self.repository.retry(zone_id, site, expected_generation=expected_generation,
            advance_beyond_fence=advance_beyond_fence, actor=owner)

    def deployments(self, actor, zone_id):
        actor.require("observability.zone.read")
        self.repository.one(zone_id)
        return [
            self._deployment(row) for row in self.repository.deployment_records(zone_id)
        ]

    def _deployment(self, row, config=None):
        job = self.job_lookup(row["job_id"])
        status = job["status"] if job else "needs_attention"
        version = self.repository.applied_version(row, job)
        name = (
            published_site_name(
                row, config if config is not None else self.repository.store.network()
            )
            if version
            else None
        )
        return ZoneDeployment(
            dnsName=name,
            site=row["site"],
            vpsId=row["host_id"],
            operationId=row["job_id"],
            status=status,
            generation=row["generation"],
            otlpUrl=(
                f"http://{row['mesh_ip']}:{ingestion_port(row['id'])}"
                if version >= INGEST_BUNDLE_VERSION
                else None
            ),
            grafanaUrl=(
                f"http://{row['mesh_ip']}:{grafana_port(row['id'])}"
                if version
                else None
            ),
        )

    def grafana_credentials(self, actor, zone_id, site):
        actor.require("observability.zone.manage")
        self.repository.one(zone_id)
        for row in sorted(self.repository.deployment_records(zone_id), key=lambda row: row['site'] != 'primary'):
            if row["site"] == site:
                deployment = self._deployment(row)
                if not deployment.grafanaUrl:
                    raise DomainError("conflict", "Grafana has not been deployed")
                return {
                    "url": deployment.grafanaUrl,
                    "username": "admin",
                    "password": self.decrypt(row["credential"])["password"],
                }
        raise DomainError("not_found", "Deployment site not found")

    def list(self, actor):
        actor.require("observability.zone.read")
        result = []
        for zone in self.repository.list():
            states = {
                self._deployment(row).status
                for row in self.repository.deployment_records(zone.id)
            }
            if not states or states == {"queued"}:
                status = "pending"
            elif states == {"succeeded"}:
                status = "deployed"
            elif states <= {"queued", "running", "succeeded"}:
                status = "deploying"
            else:
                status = "needs_attention"
            result.append(zone.model_copy(update={"status": status}))
        return result

    def runtime(
        self,
        actor,
        application_id,
        environment_id,
        service_id,
        *,
        lifetime_seconds=86400,
    ):
        with self.projects.transaction() as records:
            application = records.one("applications", application_id)
            actor.require("application.deploy", [application.projectId])
            environment = records.one("environments", environment_id)
            service = records.one("services", service_id)
            if (
                environment.applicationId != application_id
                or service.applicationId != application_id
                or service.discoveryStatus == "missing"
            ):
                raise DomainError(
                    "not_found", "Service or environment not found in application"
                )
            zone_id = records.observability_zone(application.projectId)
        if zone_id is None:
            raise DomainError("not_found", "Project has no observability zone")
        config = self.repository.store.network()
        endpoints, fallback_endpoints = [], []
        expected_backends = set()
        for row in sorted(self.repository.deployment_records(zone_id), key=lambda row: row['site'] != 'primary'):
            deployment = self._deployment(row, config)
            if not deployment.otlpUrl:
                continue
            fallback_endpoints.append(deployment.otlpUrl)
            expected_backends.add((row['host_id'], row['mesh_ip'], ingestion_port(row['id'])))
            endpoints.append(
                f"http://{deployment.dnsName}:{ingestion_port(row['id'])}"
                if deployment.dnsName
                else deployment.otlpUrl
            )
        expected_sites = 2 if self.repository.one(zone_id).recovery else 1
        mode = self.repository.one(zone_id).ingestionMode
        if (not endpoints or mode == 'two-receipt' and len(endpoints) != expected_sites):
            raise DomainError(
                "unavailable", "Observability ingest sites are not deployed"
            )
        primary_endpoint = fallback_endpoints[0]
        if mode == 'available-site' and len(expected_backends) == 2:
            from platform_backend.modules.traffic.repository import TrafficRepository
            public_endpoint = TrafficRepository(self.repository.store).public_otlp_endpoint(zone_id, expected_backends)
            if public_endpoint:
                endpoints.insert(0, public_endpoint)
                primary_endpoint = public_endpoint
        expires = datetime.now(UTC) + timedelta(seconds=lifetime_seconds)
        token = issue_token(
            bytes.fromhex(self.repository.signing_key(zone_id)),
            application.projectId,
            int(expires.timestamp()),
        )
        attributes = {
            "platform.project.id": application.projectId,
            "platform.application.id": application_id,
            "platform.environment.id": environment_id,
            "platform.service.id": service_id,
            "deployment.environment.name": environment.kind,
        }
        return ObservabilityRuntime(
            zoneId=zone_id,
            expiresAt=expires,
            endpoints=endpoints,
            fallbackEndpoints=fallback_endpoints,
            dnsServers=[config["mesh_hub_ip"]] if config.get("mesh_hub_ip") else [],
            environment={
                "OTEL_EXPORTER_OTLP_ENDPOINT": primary_endpoint,
                "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
                "OTEL_EXPORTER_OTLP_HEADERS": "Authorization="
                + quote("Bearer " + token, safe=""),
                "OTEL_RESOURCE_ATTRIBUTES": ",".join(
                    f"{key}={quote(value, safe='')}"
                    for key, value in attributes.items()
                ),
                "OTEL_SERVICE_NAME": service.key,
                **project_export_settings(application.projectId),
            },
        )

    def assignment(self, actor, project_id):
        actor.require("observability.read", [project_id])
        with self.projects.transaction() as records:
            zone_id = records.observability_zone(project_id)
        return ProjectObservabilityZone(projectId=project_id, zoneId=zone_id)

    def assign(self, actor, project_id, zone_id):
        actor.require("observability.zone.manage")
        self.repository.one(zone_id)
        with self.projects.transaction() as records:
            existing = records.observability_zone(project_id)
            if existing is not None and existing != zone_id:
                raise DomainError(
                    "conflict", "Project already belongs to another observability zone"
                )
            if existing is None:
                records.assign_observability_zone(project_id, zone_id)
        return ProjectObservabilityZone(projectId=project_id, zoneId=zone_id)
