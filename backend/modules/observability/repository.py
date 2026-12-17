"""Persistence for observability zone desired state."""

import json
import time
from contextlib import nullcontext
from secrets import token_hex, token_urlsafe

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata
from sqlalchemy import (
    Column,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    insert,
    delete,
    select,
    update,
)

from .models import MetricWidget, ObservabilityZone
from .reconcile import allows_host
from . import recovery_staging


def delivery_safety_configurations(connection):
    """Control-project/host metadata only; never credentials or another checkout."""
    from .monitoring_repository import monitoring
    from .models import MonitoringConfiguration
    return [MonitoringConfiguration.model_validate_json(raw) for raw in
        connection.scalars(select(monitoring.c.payload))]


zones = Table(
    "observability_zones",
    metadata,
    Column("id", String, primary_key=True),
    Column("name", String, nullable=False, unique=True),
    Column("payload", Text, nullable=False),
)


deployments = Table(
    "observability_deployments",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("zone_id", ForeignKey(zones.c.id), nullable=False),
    Column("site", String, nullable=False),
    Column("host_id", String, nullable=False),
    Column("mesh_ip", String, nullable=False),
    Column("job_id", String, unique=True),
    Column("generation", Integer, nullable=False, server_default="1"),
    Column("credential", Text, nullable=False),
    UniqueConstraint("zone_id", "site"),
)


signing_keys = Table(
    "observability_signing_keys",
    metadata,
    Column("zone_id", ForeignKey(zones.c.id), primary_key=True),
    Column("credential", Text, nullable=False),
)
INGEST_BUNDLE_VERSION = 3
READ_BUNDLE_VERSION = 4
HOST_BUNDLE_VERSION = 5
JOURNAL_BUNDLE_VERSION = 6
GRAFANA_TENANT_BUNDLE_VERSION = 7
HOST_METRIC_LABELS_VERSION = 8
SIGNAL_REPLAY_VERSION = 9
GRAFANA_SQLITE_VERSION = 10
BOUNDED_RESOURCE_VERSION = 11
GRAFANA_OAUTH_VERSION = 12
BATCHED_RECEIPTS_VERSION = 13
LIVE_HOST_METRICS_VERSION = 14
INDEXED_RECEIPT_RETENTION_VERSION = 15
MINIMAL_METRICS_VERSION = 16
TEMPO_PROTOBUF_VERSION = 17
GRAFANA_VIEWER_EXPLORE_VERSION = 18
TEMPO_MEMORY_BUNDLE_VERSION = 19
AVAILABLE_SITE_HA_VERSION = 20
JOURNAL_STARTUP_VERSION = 21
JOURNAL_INDEX_PREPARATION_VERSION = 22
JOURNAL_REPLAY_DIAGNOSTICS_VERSION = 23
JOURNAL_REPLAY_ACK_VERSION = 24
JOURNAL_TEMP_STORAGE_VERSION = 25
RECOVERY_MEMORY_BUNDLE_VERSION = 26
BUNDLE_VERSION = RECOVERY_MEMORY_BUNDLE_VERSION


def ingestion_port(deployment_id):
    return 30000 + deployment_id


def grafana_port(deployment_id):
    return 19000 + deployment_id


def metrics_sidecar_port(deployment_id):
    return 45000 + deployment_id


class ZoneRepository:
    def __init__(self, store):
        self.store = store
        self.engine = store.engine

    def signing_key(self, zone_id):
        # Existing keys are immutable read material. Avoid a FOR UPDATE and
        # durability wait on every dashboard/collector query; creation retains
        # the serialized writer path below and rechecks after acquiring it.
        with self.engine.connect() as connection:
            credential = connection.scalar(select(signing_keys.c.credential).where(
                signing_keys.c.zone_id == zone_id))
        if credential is not None:
            return self.store.decrypt(credential)['key']
        with self.engine.begin() as connection:
            if self.engine.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            query = select(zones.c.id).where(zones.c.id == zone_id)
            if self.engine.dialect.name == "postgresql":
                query = query.with_for_update()
            if connection.execute(query).scalar_one_or_none() is None:
                raise DomainError("not_found", "Observability zone not found")
            credential = connection.execute(
                select(signing_keys.c.credential).where(
                    signing_keys.c.zone_id == zone_id
                )
            ).scalar_one_or_none()
            if credential is None:
                key = token_hex(32)
                connection.execute(
                    insert(signing_keys).values(
                        zone_id=zone_id, credential=self.store.encrypt({"key": key})
                    )
                )
                return key
            return self.store.decrypt(credential)["key"]

    def _enqueue_sites(self, connection, zone_id, placements, *, external_collectors=False):
        if self.engine.dialect.name == "postgresql":
            connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721422)")
        for site, host in placements.items():
            registered = connection.execute(
                select(collectors.c.zone_id)
                .where(collectors.c.host_id == host["id"], collectors.c.enabled == 1)
            ).first()
            if registered and (not external_collectors or registered[0] != zone_id):
                raise DomainError("conflict", "Stop the standalone collector before deploying a zone site")
            record = connection.execute(
                insert(deployments)
                .values(
                    zone_id=zone_id,
                    site=site,
                    host_id=host["id"],
                    mesh_ip=host["mesh_ip"],
                    credential=self.store.encrypt({"password": token_urlsafe(32)}),
                )
                .returning(deployments.c.id)
            ).scalar_one()
            if grafana_port(record) >= 30000:
                raise DomainError("conflict", "Observability port pool exhausted")
            self._enqueue(connection, record, host["id"], zone_id, site, 1)

    def _enqueue(self, connection, deployment_id, host_id, zone_id, site, generation,
                 *, actor=None, operator_floor=None):
        payload = {"zoneId": zone_id, "site": site, "bundleVersion": BUNDLE_VERSION}
        if operator_floor is not None:
            # Operator supplied lower bound, not a server attestation of native state.
            payload['operatorFenceFloor'] = operator_floor
        job = self.store.enqueue(
            host_id,
            "observability.deploy",
            payload,
            f"{zone_id}:{site}:{generation}",
            connection=connection,
            **({'actor': actor} if actor is not None else {}),
        )
        connection.execute(
            update(deployments)
            .where(deployments.c.id == deployment_id)
            .values(job_id=job["id"], generation=generation)
        )
        return job['id']

    def retry(self, zone_id, site, *, expected_generation=None, advance_beyond_fence=None,
              actor=None):
        floor = advance_beyond_fence is not None
        if ((expected_generation is None) != (advance_beyond_fence is None)
                or (floor and (type(expected_generation) is not int
                    or not 1 <= expected_generation <= 2**31 - 1
                    or type(advance_beyond_fence) is not int
                    or not 1 <= advance_beyond_fence <= 2**63 - 1))):
            raise DomainError('invalid_input', 'A bounded generation and fence pair is required')
        from platform_backend.modules.vps.repository import jobs
        with self.engine.begin() as connection:
            if self.engine.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            recovery_staging.lock_placement(connection, in_sqlite_write=True)
            from .site_migration_ownership import reject
            reject(connection, zone_id)
            query = select(deployments).where(
                deployments.c.zone_id == zone_id, deployments.c.site == site
            )
            if self.engine.dialect.name == "postgresql":
                query = query.with_for_update()
            row = connection.execute(query).mappings().one_or_none()
            if row is None:
                raise DomainError("not_found", "Deployment site not found")
            if not allows_host(self.store, row['host_id']):
                raise DomainError('unavailable', 'Observability VPS is outside reconciliation scope')
            if floor and row['generation'] != expected_generation:
                raise DomainError('revision_mismatch', 'Observability deployment generation changed')
            job = connection.execute(select(jobs).where(jobs.c.id == row['job_id'])).mappings().first()
            if floor:
                if job and job['status'] in ('queued', 'running', 'cancel_requested'):
                    raise DomainError('conflict', 'Observability deployment is in progress')
                generation = max(row['generation'] + 1, advance_beyond_fence // 1000000 + 1)
                # The persisted generation is a PostgreSQL INTEGER; reserve a
                # full one-million fence range without relying on bigint coercion.
                if generation > 2**31 - 1:
                    raise DomainError('invalid_input', 'Observability deployment generation exhausted')
                return self._enqueue(connection, row['id'], row['host_id'], zone_id, site, generation,
                    actor=actor, operator_floor=dict(expectedGeneration=expected_generation,
                        advanceBeyondFence=advance_beyond_fence))
            if job is None or job["status"] in (
                "failed",
                "needs_attention",
                "cancelled",
            ):
                self._enqueue(
                    connection,
                    row["id"],
                    row["host_id"],
                    zone_id,
                    site,
                    row["generation"] + 1,
                )
            elif job["status"] == "succeeded":
                if json.loads(job["result"]).get("bundleVersion", 1) >= BUNDLE_VERSION:
                    raise DomainError("conflict", "Deployment already succeeded")
                self._enqueue(
                    connection,
                    row["id"],
                    row["host_id"],
                    zone_id,
                    site,
                    row["generation"] + 1,
                )

    def deployment_records(self, zone_id=None):
        query = select(deployments).order_by(deployments.c.id)
        if zone_id is not None:
            query = query.where(deployments.c.zone_id == zone_id)
        with self.engine.connect() as connection:
            return [dict(row) for row in connection.execute(query).mappings()]

    def applied_version(self, row, job):
        return self.applied_result(row, job).get('bundleVersion', 0)

    def applied_result(self, row, job):
        if not job or job["status"] != "succeeded":
            from platform_backend.modules.vps.repository import jobs
            # Human-owned retries add the actor to enqueue's idempotency
            # namespace. Keep both histories, bounded by the exact site marker;
            # validate immutable input as well, never infer placement from text.
            query = select(jobs).where(
                jobs.c.host_id == row['host_id'],
                jobs.c.kind == 'observability.deploy', jobs.c.status == 'succeeded',
                jobs.c.idempotency.contains(f":{row['zone_id']}:{row['site']}:", autoescape=True),
            ).order_by(jobs.c.created_at.desc(), jobs.c.id.desc())
            job = None
            with self.engine.connect() as connection:
                for candidate in connection.execute(query).mappings():
                    try:
                        payload = json.loads(candidate['input'])
                    except (TypeError, ValueError):
                        continue
                    if isinstance(payload, dict) and payload.get('zoneId') == row['zone_id'] and payload.get('site') == row['site']:
                        job = candidate
                        break
        return json.loads(job["result"]) if job else {}

    def fanout_endpoints(self, zone_id, *, applying_site=None):
        if self.one(zone_id).ingestionMode != 'available-site':
            return []
        rows = sorted(self.deployment_records(zone_id), key=lambda row: row['site'] != 'primary')
        if len(rows) != 2:
            return []
        for row in rows:
            if row['site'] == applying_site:
                # Only the builder of this exact new bundle may provision its
                # local independent queues before its deployment commits.
                continue
            applied = self.applied_result(row, self.store.get_job(row['job_id']))
            if (applied.get('bundleVersion', 0) < AVAILABLE_SITE_HA_VERSION or
                    applied.get('ingestionMode') != 'available-site'):
                return []
        return [f"http://{row['mesh_ip']}:{ingestion_port(row['id'])}" for row in rows]

    def create(self, zone, placements):
        from sqlalchemy.exc import IntegrityError

        try:
            with self.engine.begin() as connection:
                connection.execute(
                    insert(zones).values(
                        id=zone.id,
                        name=zone.name.casefold(),
                        payload=zone.model_dump_json(),
                    )
                )
                self._enqueue_sites(connection, zone.id, placements,
                    external_collectors=zone.ingestionMode == 'available-site')
        except IntegrityError as exc:
            raise DomainError("conflict", "Observability zone already exists") from exc
        return zone

    def _locked_zone(self, connection, zone_id, expected):
        query = select(zones.c.payload).where(zones.c.id == zone_id)
        if self.engine.dialect.name == 'postgresql':
            query = query.with_for_update()
        raw = connection.scalar(query)
        if raw is None:
            raise DomainError('not_found', 'Observability zone not found')
        zone = ObservabilityZone.model_validate_json(raw)
        if zone.revision != expected:
            raise DomainError('revision_mismatch', 'Observability zone changed')
        return zone

    def prepare_recovery_hold(self, zone_id, recovery, expected, actor):
        from platform_backend.modules.vps.repository import audit

        with self.engine.begin() as connection:
            recovery_staging.lock_placement(connection)
            zone = self._locked_zone(connection, zone_id, expected)
            if zone.recovery is not None:
                raise DomainError('conflict', 'Recovery is already configured')
            hold = recovery_staging.current_hold(connection, zone_id)
            if hold is not None:
                if hold.revision != expected or hold.recovery != recovery:
                    raise DomainError('conflict', 'A different storage recovery plan is held')
                return recovery_staging.hold_status(connection, zone_id, hold)
            if recovery_staging.storage_recovery_only(connection, zone_id):
                raise DomainError('conflict', 'Storage recovery is already staged')
            self._require_staged_primary_ready(connection, zone_id)
            self._validate_staged_collectors(connection, zone, recovery)
            hold = recovery_staging.create_hold(connection, zone_id, zone.primary.vpsId, recovery, expected)
            blockers = recovery_staging.admission_blockers(connection, hold)
            if (len(blockers) > recovery_staging.MAX_BLOCKERS
                    or any(recovery_staging.monitoring_attempt(row, zone_id) is None for row in blockers)):
                recovery_staging.reject_blockers(blockers)
            audit(self.store, zone.primary.vpsId, 'observability.recovery-hold.requested', actor=actor.user_id,
                  details={'zoneId': zone.id, 'holdId': hold.id, 'recoveryVpsId': recovery.vpsId,
                           'zoneRevision': expected}, connection=connection)
            return recovery_staging.hold_status(connection, zone_id, hold)

    def recovery_hold(self, zone_id):
        with self.engine.connect() as connection:
            hold = recovery_staging.current_hold(connection, zone_id)
            return recovery_staging.hold_status(connection, zone_id, hold) if hold is not None else None

    def cancel_recovery_hold(self, zone_id, hold_id, expected, actor):
        from platform_backend.modules.vps.repository import audit, jobs

        with self.engine.begin() as connection:
            recovery_staging.lock_placement(connection)
            zone = self._locked_zone(connection, zone_id, expected)
            hold = recovery_staging.current_hold(connection, zone_id)
            if hold is None or hold.id != hold_id or hold.revision != expected or zone.recovery is not None:
                raise DomainError('conflict', 'Storage recovery hold changed')
            if hold.inspectWitness is not None:
                # Claim and this conditional update serialize on the same row.
                # A nonzero claim may already have handed off work to the agent.
                inspection = hold.inspectWitness
                changed = connection.execute(update(jobs).where(
                    jobs.c.id == inspection.operationId, jobs.c.host_id == hold.primaryVpsId,
                    jobs.c.kind == recovery_staging.INSPECT_WITNESS_KIND,
                    jobs.c.fence == 0, jobs.c.status.in_(('queued', 'cancelled')),
                ).values(status='cancelled', updated_at=time.time(), lease_until=0)).rowcount
                if changed != 1:
                    raise DomainError('conflict', 'A claimed native fence requires activation or explicit floor reconciliation')
            recovery_staging.remove_hold(connection, zone_id)
            audit(self.store, zone.primary.vpsId, 'observability.recovery-hold.cancelled', actor=actor.user_id,
                  details={'zoneId': zone.id, 'holdId': hold.id, 'zoneRevision': expected}, connection=connection)

    def request_recovery_inspect(self, zone_id, hold_id, request, actor):
        with self.engine.begin() as connection:
            recovery_staging.lock_placement(connection)
            zone = self._locked_zone(connection, zone_id, request.expectedRevision)
            hold = recovery_staging.current_hold(connection, zone_id)
            if (hold is None or hold.id != hold_id or hold.revision != request.expectedRevision
                    or hold.primaryVpsId != zone.primary.vpsId or zone.recovery is not None):
                raise DomainError('conflict', 'Storage recovery hold changed')
            if hold.inspectWitness is not None:
                if hold.inspectWitness.request != request:
                    raise DomainError('conflict', 'An immutable inspection is already held')
                return hold.inspectWitness
            return recovery_staging.save_inspect_intent(connection, self.store, zone_id, hold, request, actor)

    def resume_recovery_inspect(self, zone_id, hold_id, request, actor):
        from platform_backend.modules.vps.repository import audit, jobs

        with self.engine.begin() as connection:
            recovery_staging.lock_placement(connection)
            zone = self._locked_zone(connection, zone_id, request.expectedRevision)
            hold = recovery_staging.current_hold(connection, zone_id)
            if (hold is None or hold.id != hold_id or hold.revision != request.expectedRevision
                    or hold.primaryVpsId != zone.primary.vpsId or zone.recovery is not None
                    or hold.inspectWitness is None):
                raise DomainError('conflict', 'Storage recovery inspection changed')
            now = time.time()
            if (not hold.inspectWitness.request.observedAt <= request.observedAt <= now
                    or now - request.observedAt > recovery_staging.MAX_WITNESS_AGE):
                raise DomainError('conflict', 'Resume requires a fresh pinned observation of the same instance')
            recovery_staging.inspect_plan(connection, zone_id, hold, lock=True)
            operation = hold.inspectWitness.operationId
            previous = connection.execute(select(jobs.c.status, jobs.c.error, jobs.c.fence)
                .where(jobs.c.id == operation)).mappings().one()
            if (previous['fence'] != request.expectedAttempt or previous['status'] != 'succeeded'
                    and (previous['status'] != 'needs_attention'
                         or previous['error'] != recovery_staging.INSPECT_RECEIPT_UNAVAILABLE)):
                raise DomainError('conflict', 'The inspection attempt is not eligible to resume')
            inspection = hold.inspectWitness
            if previous['status'] == 'succeeded' and not inspection.lookupOnly:
                inspection = inspection.model_copy(update={'lookupOnly': True})
                recovery_staging.store_hold(connection, zone_id, hold.model_copy(update={'inspectWitness': inspection}))
            connection.execute(update(jobs).where(jobs.c.id == operation).values(
                status='queued', owner=None, updated_at=now, lease_until=0,
                actor_user_id=actor.user_id if actor.session_id else None,
                actor_session_id=actor.session_id,
            ))
            audit(self.store, hold.primaryVpsId, 'observability.recovery-hold.inspect-resumed', actor=actor.user_id,
                  operation_id=operation, details={'zoneId': zone.id, 'holdId': hold.id,
                      'expectedAttempt': request.expectedAttempt, 'previousStatus': previous['status'],
                      'previousError': previous['error'], 'evidenceSha256': request.evidenceSha256},
                  connection=connection)
            return inspection

    def _hold_for_activation(self, connection, zone_id, hold_id, expected, recovery):
        hold = recovery_staging.current_hold(connection, zone_id)
        if hold is None or hold.id != hold_id or hold.revision != expected or hold.recovery != recovery:
            raise DomainError('conflict', 'Storage recovery hold or plan changed')
        return hold

    def configure_with_recovery_proof(self, zone_id, recovery, expected, placements, hold_id, proofs, actor):
        with self.engine.connect() as connection:
            hold = self._hold_for_activation(connection, zone_id, hold_id, expected, recovery)
            plan = recovery_staging.witness_plan(connection, zone_id, hold, proofs)
        recovery_staging.verify_native_witnesses(self.store, plan)
        return self.configure(zone_id, recovery, 'available-site', expected, placements,
            storage_recovery_only=True, verified_hold=(hold_id, proofs, plan, actor))

    def configure(self, zone_id, recovery, mode, expected, placements, *, storage_recovery_only=False,
                  verified_hold=None):
        """Add a recovery site without replacing primary data or collector IDs."""
        from platform_backend.modules.vps.repository import audit, jobs as control_jobs
        with self.engine.begin() as connection:
            recovery_staging.lock_placement(connection)
            from .site_migration_ownership import reject
            reject(connection, zone_id)
            zone = self._locked_zone(connection, zone_id, expected)
            if zone.recovery is not None and zone.recovery != recovery:
                raise DomainError('conflict', 'Existing recovery placement cannot be replaced')
            if zone.ingestionMode == 'available-site' and mode != zone.ingestionMode:
                raise DomainError('conflict', 'Drain producer fanout queues before changing durability mode')
            hold = recovery_staging.current_hold(connection, zone_id)
            if hold is not None and verified_hold is None:
                raise DomainError('conflict', 'Activate or cancel the existing storage recovery hold')
            if verified_hold is not None and hold is None:
                raise DomainError('conflict', 'Storage recovery hold changed')
            stage = storage_recovery_only and (hold is not None or not recovery_staging.storage_recovery_only(connection, zone_id))
            if stage and (mode != 'available-site' or zone.recovery is not None):
                raise DomainError('conflict', 'Stage storage-only before adding available-site recovery')
            if mode == 'available-site':
                from .monitoring_repository import monitoring
                native = connection.scalar(select(monitoring.c.payload).where(monitoring.c.zone_id == zone_id))
                if native and json.loads(native)['vpsId'] == recovery.vpsId:
                    raise DomainError('conflict', 'Monitoring primary and recovery must use different VPS')
            deployments_query = select(deployments).where(
                deployments.c.zone_id == zone_id,
            ).order_by(deployments.c.id)
            if self.engine.dialect.name == 'postgresql':
                deployments_query = deployments_query.with_for_update()
            rows = list(connection.execute(deployments_query).mappings())
            for row in rows:
                status = connection.scalar(select(control_jobs.c.status).where(
                    control_jobs.c.id == row['job_id']))
                if status in ('queued', 'running'):
                    raise DomainError('conflict', 'Observability deployment is in progress')
            if stage:
                self._require_staged_primary_ready(connection, zone_id)
                self._validate_staged_collectors(connection, zone, recovery)
                if verified_hold is None:
                    recovery_staging.stage_storage_recovery(connection, zone_id)
                else:
                    hold_id, proofs, verified_plan, actor = verified_hold
                    hold = self._hold_for_activation(connection, zone_id, hold_id, expected, recovery)
                    if recovery_staging.witness_plan(connection, zone_id, hold, proofs, lock=True) != verified_plan:
                        raise DomainError('conflict', 'Monitoring witness changed after receipt verification')
                    recovery_staging.stage_storage_recovery(connection, zone_id, held=True,
                                                           inspection=hold.inspectWitness)
                    recovery_staging.remove_hold(connection, zone_id)
                    audit(self.store, zone.primary.vpsId, 'observability.recovery-hold.activated',
                          actor=actor.user_id, connection=connection,
                          details={'zoneId': zone.id, 'holdId': hold.id, 'zoneRevision': expected + 1,
                                   'witnesses': [proof.model_dump(mode='json') for proof in proofs],
                                   **({'inspectWitness': hold.inspectWitness.model_dump(mode='json')}
                                      if hold.inspectWitness else {})})
            value = zone.model_copy(update=dict(recovery=recovery,
                ingestionMode=mode, revision=zone.revision+1))
            connection.execute(update(zones).where(zones.c.id == zone_id).values(payload=value.model_dump_json()))
            if not any(row['site'] == 'recovery' for row in rows):
                self._enqueue_sites(connection, zone_id, {'recovery': placements['recovery']},
                    external_collectors=mode == 'available-site')
            for row in rows:
                self._enqueue(connection, row['id'], row['host_id'], zone_id,
                    row['site'], row['generation']+1)
        return value

    def _require_staged_primary_ready(self, connection, zone_id):
        from platform_backend.modules.vps.repository import jobs

        primary = connection.execute(
            select(jobs.c.status, jobs.c.result).select_from(deployments)
            .join(jobs, jobs.c.id == deployments.c.job_id)
            .where(deployments.c.zone_id == zone_id, deployments.c.site == 'primary'),
        ).mappings().one_or_none()
        if (primary is None or primary['status'] != 'succeeded'
                or json.loads(primary['result'] or '{}').get('bundleVersion', 0) < JOURNAL_INDEX_PREPARATION_VERSION):
            raise DomainError('conflict', 'Storage recovery requires a committed ready primary journal bundle')

    def _validate_staged_collectors(self, connection, zone, recovery):
        from platform_backend.modules.vps.repository import jobs

        query = select(
            collectors.c.host_id, collectors.c.zone_id, collectors.c.enabled, jobs.c.status, jobs.c.result,
        ).select_from(collectors).outerjoin(jobs, jobs.c.id == collectors.c.job_id).where(
            collectors.c.host_id.in_((zone.primary.vpsId, recovery.vpsId)),
        )
        for collector in connection.execute(query).mappings():
            if collector['host_id'] == zone.primary.vpsId and collector['enabled']:
                raise DomainError('conflict', 'An enabled standalone primary collector requires a handoff plan')
            result = json.loads(collector['result'] or '{}')
            if collector['status'] != 'succeeded' or result.get('enabled') is not bool(collector['enabled']):
                raise DomainError('conflict', 'The existing standalone collector has no committed readiness or stop proof')
            if collector['enabled'] and (
                collector['zone_id'] != zone.id or result.get('bundleVersion', 0) < HOST_BUNDLE_VERSION
            ):
                raise DomainError('conflict', 'Recovery requires a ready standalone collector for this zone')

    def ensure_deployments(self, zone_id, placements):
        # Serialize site ownership with standalone collector changes before row locks.
        with self.engine.begin() as connection:
            if self.engine.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721422)")
            query = select(zones.c.id).where(zones.c.id == zone_id)
            if self.engine.dialect.name == "postgresql":
                query = query.with_for_update()
            connection.execute(query).scalar_one()
            exists = connection.execute(
                select(deployments.c.id)
                .where(deployments.c.zone_id == zone_id)
                .limit(1)
            ).first()
            if not exists:
                self._enqueue_sites(connection, zone_id, placements)

    def one(self, zone_id):
        with self.engine.connect() as connection:
            payload = connection.execute(
                select(zones.c.payload).where(zones.c.id == zone_id)
            ).scalar_one_or_none()
        if payload is None:
            raise DomainError("not_found", "Observability zone not found")
        return ObservabilityZone.model_validate_json(payload)

    def list(self):
        with self.engine.connect() as connection:
            payloads = connection.execute(
                select(zones.c.payload).order_by(zones.c.name)
            ).scalars()
            return [ObservabilityZone.model_validate_json(item) for item in payloads]


collectors = Table(
    "observability_host_collectors",
    metadata,
    Column("host_id", ForeignKey("control_hosts.id"), primary_key=True),
    Column("zone_id", ForeignKey(zones.c.id), nullable=False, index=True),
    Column("generation", Integer, nullable=False),
    Column("enabled", Integer, nullable=False),
    Column("job_id", String),
)


class CollectorRepository:
    def __init__(self, store):
        self.store = store

    def get(self, host_id):
        with self.store.engine.connect() as connection:
            row = connection.execute(
                select(collectors).where(collectors.c.host_id == host_id)
            ).mappings().one_or_none()
        return dict(row) if row else None

    def many(self, host_ids):
        ids = tuple(dict.fromkeys(host_ids))
        if not ids:
            return {}
        with self.store.engine.connect() as connection:
            return {r['host_id']: dict(r) for r in connection.execute(
                select(collectors).where(collectors.c.host_id.in_(ids))).mappings()}

    def list(self, zone_id):
        with self.store.engine.connect() as connection:
            return [
                dict(row) for row in connection.execute(
                    select(collectors).where(collectors.c.zone_id == zone_id)
                    .order_by(collectors.c.host_id)
                ).mappings()
            ]

    def ensure_enabled(self, zone_id, host_id):
        return self.configure(zone_id, host_id, True, None, "service:control")

    def prepare_fanout(self, record):
        """Reconcile existing collector queues once both new gateways are live."""
        if not allows_host(self.store, record['host_id']):
            return
        with self.store.engine.begin() as connection:
            recovery_staging.lock_placement(connection)
            row = connection.execute(select(collectors).where(
                collectors.c.host_id == record['host_id']).with_for_update()).mappings().first()
            if not row or not row['enabled'] or row['job_id'] != record['job_id']:
                return
            from platform_backend.modules.vps.repository import jobs
            job = connection.execute(select(jobs.c.status, jobs.c.result).where(
                jobs.c.id == row['job_id'])).mappings().first()
            if not job or job['status'] != 'succeeded' or json.loads(job['result'] or '{}').get('fanoutEnabled'):
                return
            self.relay_handoff(row['host_id'], connection)

    def relay_handoff(self, host_id, connection):
        """One generation change after the first durable ICMP sample."""
        if not allows_host(self.store, host_id):
            return
        recovery_staging.lock_placement(connection, in_sqlite_write=True)
        from .collector_retirement import retiring
        if retiring(connection, host_id):
            return
        row = connection.execute(select(collectors).where(collectors.c.host_id == host_id)
                                 .with_for_update()).mappings().first()
        if row is None or not row['enabled']:
            return
        if recovery_staging.collector_paused(connection, row['zone_id'], host_id):
            return
        generation = row['generation'] + 1
        request = {'zoneId': row['zone_id'], 'vpsId': host_id, 'generation': generation,
                   'enabled': True, 'requestedBy': 'service:control'}
        job = self.store.enqueue(host_id, 'observability.collector', request,
            f'collector:{generation}', connection=connection)
        connection.execute(update(collectors).where(collectors.c.host_id == host_id)
                           .values(generation=generation, job_id=job['id']))

    def configure(self, zone_id, host_id, enabled, revision, actor_id):
        with self.store.engine.begin() as connection:
            recovery_staging.lock_placement(connection)
            automatic = revision is None
            from .collector_retirement import retiring
            if retiring(connection, host_id):
                if automatic:
                    return None
                raise DomainError('conflict', 'Source host collector is retired by a VPS migration')
            row = connection.execute(
                select(collectors).where(collectors.c.host_id == host_id)
            ).mappings().one_or_none()
            zones_to_check = {zone_id, row['zone_id']} if row else {zone_id}
            if any(recovery_staging.collector_paused(connection, zone, host_id) for zone in zones_to_check):
                if automatic:
                    return None
                raise DomainError('conflict', 'Collector changes outside the storage recovery sites are held')
            current = row["generation"] if row else 0
            if automatic and row:
                return None
            if not automatic and revision != current:
                raise DomainError("revision_mismatch", "Collector configuration changed")
            if row and row["zone_id"] != zone_id:
                previous = self.store.get_job(row["job_id"])
                if row["enabled"] or not previous or previous["status"] != "succeeded":
                    raise DomainError("conflict", "Stop the existing VPS collector before changing zone")
            # A built-in site collector owns host log cursors for that machine.
            built_in = connection.execute(
                select(deployments.c.zone_id, deployments.c.site).where(deployments.c.host_id == host_id).limit(1)
            ).first()
            external = row and row['zone_id'] == zone_id and built_in and built_in[0] == zone_id
            if built_in and not external:
                if automatic:
                    return None
                raise DomainError("conflict", "VPS already has a zone site collector")
            if (enabled and external and built_in.site == 'primary'
                    and recovery_staging.storage_recovery_only(connection, zone_id)):
                raise DomainError('conflict', 'The existing primary collector retains its queue during storage recovery')
            generation = current + 1
            request = {
                "zoneId": zone_id, "vpsId": host_id, "generation": generation,
                "enabled": enabled, "requestedBy": actor_id,
            }
            job = self.store.enqueue(
                host_id, "observability.collector", request,
                f"collector:{generation}", connection=connection,
            )
            values = {
                "zone_id": zone_id, "generation": generation,
                "enabled": int(enabled), "job_id": job["id"],
            }
            if row:
                connection.execute(
                    update(collectors).where(collectors.c.host_id == host_id)
                    .values(**values)
                )
            else:
                connection.execute(insert(collectors).values(host_id=host_id, **values))
        return self.get(host_id)


workload_identities = Table(
    "observability_workload_identities",
    metadata,
    Column("id", String, primary_key=True),
    Column("project_id", String, nullable=False, index=True),
    Column("application_id", String, nullable=False),
    Column("environment_id", String, nullable=False),
    Column("service_id", String, nullable=False),
    Column("zone_id", ForeignKey(zones.c.id), nullable=True),
    Column("secret_hash", String, nullable=False),
    Column("revoked", Integer, nullable=False, server_default="0"),
)


class WorkloadRepository:
    def __init__(self, engine):
        self.engine = engine

    def create(self, record, connection=None):
        if connection is not None:
            connection.execute(insert(workload_identities).values(**record))
            return
        with self.engine.begin() as connection:
            connection.execute(insert(workload_identities).values(**record))

    def get(self, ident, *, connection=None):
        from platform_backend.infrastructure.metadata_reads import metadata_read
        with (nullcontext(connection) if connection is not None else self.engine.connect()) as current:
            def read():
                row = current.execute(select(workload_identities).where(workload_identities.c.id == ident)).mappings().one_or_none()
                return dict(row) if row else None
            return metadata_read(current, ('workload.metadata', ident), read)

    def list(self, application_id):
        with self.engine.connect() as connection:
            return [
                dict(row) for row in connection.execute(
                    select(workload_identities)
                    .where(workload_identities.c.application_id == application_id)
                    .order_by(workload_identities.c.id)
                ).mappings()
            ]

    def revoke(self, ident):
        with self.engine.begin() as connection:
            connection.execute(
                update(workload_identities).where(workload_identities.c.id == ident)
                .values(revoked=1)
            )

metric_widgets = Table(
    "observability_metric_widgets",
    metadata,
    Column("id", String, primary_key=True),
    Column("project_id", String, nullable=False, index=True),
    Column("revision", Integer, nullable=False),
    Column("payload", Text, nullable=False),
)


class MetricWidgetRepository:
    def __init__(self, engine):
        self.engine = engine

    def list(self, project_id):
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(metric_widgets.c.payload)
                .where(metric_widgets.c.project_id == project_id).order_by(metric_widgets.c.id)
            ).scalars()
            return [MetricWidget.model_validate_json(row) for row in rows]

    def save(self, widget, previous=None):
        fields = dict(revision=widget.revision, payload=widget.model_dump_json())
        with self.engine.begin() as connection:
            if previous is None:
                connection.execute(metric_widgets.insert().values(
                    id=widget.id, project_id=widget.projectId, **fields,
                ))
            else:
                result = connection.execute(
                    update(metric_widgets).where(
                        metric_widgets.c.id == widget.id,
                        metric_widgets.c.project_id == widget.projectId,
                        metric_widgets.c.revision == previous,
                    ).values(**fields)
                )
                if not result.rowcount:
                    raise DomainError("revision_mismatch", "Widget changed. Reload the project.")
        return widget

    def remove(self, project_id, widget_id, revision):
        with self.engine.begin() as connection:
            result = connection.execute(delete(metric_widgets).where(
                metric_widgets.c.id == widget_id,
                metric_widgets.c.project_id == project_id,
                metric_widgets.c.revision == revision,
            ))
            if not result.rowcount:
                raise DomainError("revision_mismatch", "Widget changed. Reload the project.")

from .monitoring_repository import MonitoringRepository
