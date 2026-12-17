"""Fence native DNS and monitoring while adding storage to an existing zone."""

import hashlib
import ipaddress
import json
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field
from sqlalchemy import and_, delete, insert, or_, select, update

from platform_backend.common.errors import DomainError
from platform_backend.common.models import Model
from .models import ZonePlacement


_KEY_PREFIX = 'observability-storage-recovery:'
_HOLD_PREFIX = 'observability-storage-hold:'
_MONITORING_HOST = 'observability.monitoring-host'
INSPECT_WITNESS_KIND = 'observability.recovery-fence-witness'
INSPECT_RECEIPT_UNAVAILABLE = 'NATIVE_INSPECTION_RECEIPT_UNAVAILABLE'
_HISTORICAL = ('needs_attention', 'failed', 'cancelled', 'succeeded')
MAX_BLOCKERS = 20
MAX_WITNESS_AGE = 300
AGENT_PORT = 1111
JOURNAL_MAINTENANCE_KINDS = ('observability.journal-backup', 'observability.journal-restore',
                             'observability.journal-prune')
_PAUSED_JOBS = (
    'observability.dns',
    'observability.monitoring',
    'observability.monitoring-host',
    'observability.telegram-delivery',
    'observability.collector',
    *JOURNAL_MAINTENANCE_KINDS,
)


def lock_placement(connection, *, in_sqlite_write=False):
    if connection.dialect.name == 'sqlite':
        if not in_sqlite_write:
            connection.exec_driver_sql('BEGIN IMMEDIATE')
    else:
        connection.exec_driver_sql('SELECT pg_advisory_xact_lock(721422)')


def storage_recovery_only(connection, zone_id=None):
    from platform_backend.modules.vps.repository import settings

    from .site_migration_ownership import held
    if held(connection, zone_id):
        return True
    prefixes = (_KEY_PREFIX, _HOLD_PREFIX)
    match = (or_(*(settings.c.key.startswith(prefix, autoescape=True) for prefix in prefixes))
             if zone_id is None else settings.c.key.in_([prefix + zone_id for prefix in prefixes]))
    return connection.scalar(select(settings.c.key).where(match).limit(1)) is not None


OperationId = Annotated[str, Field(pattern=r'^ctrl_op_[a-f0-9]{32}$')]
HoldId = Annotated[str, Field(pattern=r'^obs_hold_[a-f0-9]{32}$')]


class PriorMonitoringAttempt(Model):
    operationId: OperationId
    lastAttempt: Annotated[int, Field(strict=True, ge=1, lt=1000000)]


class RuntimeObservation(Model):
    nativeFence: Annotated[int, Field(strict=True, ge=1, lt=2**63 - 1)]
    observedAt: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    activeComposeProcesses: Annotated[int, Field(strict=True, ge=0, le=0)]
    sameRuntimeRoot: Literal[True]
    agentBootId: Annotated[str, Field(pattern=r'^[A-Za-z0-9_-]{1,128}$')]
    evidenceSha256: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]


class MonitoringHostProof(RuntimeObservation):
    witnessOperationId: OperationId
    blockers: list[PriorMonitoringAttempt] = Field(min_length=1, max_length=MAX_BLOCKERS)
    nativeFence: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]


class RecoveryInspectRequest(RuntimeObservation):
    expectedRevision: Annotated[int, Field(strict=True, ge=1)]
    recoveryHostProofs: list[MonitoringHostProof] = Field(default_factory=list, max_length=MAX_BLOCKERS)


class RecoveryInspectResume(Model):
    expectedRevision: Annotated[int, Field(strict=True, ge=1)]
    expectedAttempt: Annotated[int, Field(strict=True, ge=1)]
    observedAt: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    evidenceSha256: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]


class HeldInspectWitness(Model):
    operationId: OperationId
    taskId: str
    instanceId: str
    fence: int
    request: RecoveryInspectRequest
    claims: list[tuple[str, str, int, float, int]]
    recoveryClaims: list[tuple[str, str, int, float, int]]
    authoritySha256: str
    lookupOnly: bool = False


class RecoveryHold(Model):
    id: HoldId
    revision: int
    primaryVpsId: str
    recovery: ZonePlacement
    createdAt: float
    inspectWitness: HeldInspectWitness | None = None


@dataclass(frozen=True)
class NativeWitness:
    host_id: str
    task: str
    boot_id: str
    authority: tuple = field(repr=False)
    claims: tuple
    controller_stamp: float | str
    fence: int | None = None
    instance: str | None = None


def require_operator(actor):
    actor.require('observability.zone.manage')
    actor.require('vps.command')
    if not (actor.session_id or (actor.admin and actor.user_id == 'service:control')):
        raise DomainError('forbidden', 'Storage recovery staging requires a human session or trusted control service')


def current_hold(connection, zone_id):
    from platform_backend.modules.vps.repository import settings

    raw = connection.scalar(select(settings.c.value).where(settings.c.key == _HOLD_PREFIX + zone_id))
    return RecoveryHold.model_validate_json(raw) if raw is not None else None


def create_hold(connection, zone_id, primary, recovery, revision):
    from platform_backend.modules.vps.repository import settings

    value = RecoveryHold(id='obs_hold_' + uuid4().hex, revision=revision, primaryVpsId=primary,
                         recovery=recovery, createdAt=time.time())
    connection.execute(insert(settings).values(key=_HOLD_PREFIX + zone_id, value=value.model_dump_json()))
    return value


def remove_hold(connection, zone_id):
    from platform_backend.modules.vps.repository import settings

    connection.execute(delete(settings).where(settings.c.key == _HOLD_PREFIX + zone_id))


def store_hold(connection, zone_id, hold):
    from platform_backend.modules.vps.repository import settings

    connection.execute(
        update(settings).where(settings.c.key == _HOLD_PREFIX + zone_id).values(value=hold.model_dump_json()),
    )


def is_staged(store, zone_id=None, *, before_execution=False):
    with store.engine.begin() as connection:
        if before_execution:
            # A worker's claim is already committed before it can acquire this
            # lock. Admission either sees that claim or this worker sees the gate.
            lock_placement(connection)
        return storage_recovery_only(connection, zone_id)


def collector_paused(connection, zone_id, host_id):
    from .site_migration_ownership import held
    if held(connection, zone_id):
        return True
    from .repository import deployments

    return storage_recovery_only(connection, zone_id) and connection.scalar(
        select(deployments.c.id).where(deployments.c.zone_id == zone_id, deployments.c.host_id == host_id),
    ) is None


def journal_maintenance_paused(connection, zone_id):
    from platform_backend.modules.vps.repository import jobs, settings
    from .repository import AVAILABLE_SITE_HA_VERSION, deployments

    markers = set(connection.scalars(select(settings.c.key).where(
        settings.c.key.in_((_KEY_PREFIX + zone_id, _HOLD_PREFIX + zone_id)),
    )))
    if _HOLD_PREFIX + zone_id in markers:
        return True
    if _KEY_PREFIX + zone_id not in markers:
        return False
    rows = connection.execute(select(deployments.c.site, jobs.c.input, jobs.c.result).select_from(deployments)
        .join(jobs, jobs.c.id == deployments.c.job_id).where(
            deployments.c.zone_id == zone_id, jobs.c.status == 'succeeded',
            jobs.c.kind == 'observability.deploy', jobs.c.host_id == deployments.c.host_id,
        ))
    ready = set()
    for site, raw_request, raw_result in rows:
        request, result = json.loads(raw_request or '{}'), json.loads(raw_result or '{}')
        if (isinstance(request, dict) and isinstance(result, dict)
                and request.get('zoneId') == result.get('zoneId') == zone_id
                and request.get('site') == result.get('site') == site
                and type(result.get('bundleVersion')) is int and type(request.get('bundleVersion')) is int
                and result['bundleVersion'] >= max(AVAILABLE_SITE_HA_VERSION, request['bundleVersion'])
                and result.get('ingestionMode') == 'available-site'):
            ready.add(site)
    return ready != {'primary', 'recovery'}


def require_journal_maintenance(store, zone_id):
    with store.engine.begin() as connection:
        lock_placement(connection)
        if journal_maintenance_paused(connection, zone_id):
            raise DomainError('conflict', 'Journal maintenance is held during storage-only recovery')


def trace_configuration_paused(store, host_id):
    from platform_backend.modules.vps.repository import settings
    from .repository import deployments

    active_recovery = select(deployments.c.id).where(
        settings.c.key == _KEY_PREFIX + deployments.c.zone_id,
        deployments.c.site == 'recovery', deployments.c.host_id == host_id,
    ).exists()
    query = select(settings.c.key, settings.c.value).where(or_(
        settings.c.key.startswith(_HOLD_PREFIX, autoescape=True), active_recovery,
    ))
    with store.engine.connect() as connection:
        return any(key.startswith(_KEY_PREFIX) or RecoveryHold.model_validate_json(value).recovery.vpsId == host_id
                   for key, value in connection.execute(query))


def admission_blockers(connection, hold=None, *, lock=False):
    from platform_backend.modules.vps.repository import jobs

    # A worker may have submitted native work before a timeout, retry or lease
    # loss. Controller failure/cancellation does not prove that native work stopped.
    # A later successful attempt also cannot attest to every earlier attempt.
    unclaimed = and_(jobs.c.fence == 0, jobs.c.status.in_(('queued', 'cancelled')))
    acknowledged = and_(jobs.c.fence == 1, jobs.c.status == 'succeeded')
    query = (
        select(jobs.c.id, jobs.c.host_id, jobs.c.kind, jobs.c.status, jobs.c.fence, jobs.c.input, jobs.c.updated_at)
        .where(
            jobs.c.kind.in_(_PAUSED_JOBS),
            or_(jobs.c.status.is_(None), jobs.c.fence.is_(None), ~(unclaimed | acknowledged),
                and_(jobs.c.kind.in_(JOURNAL_MAINTENANCE_KINDS), jobs.c.status == 'queued')),
        )
        .order_by(jobs.c.created_at.desc(), jobs.c.id.desc()).limit(MAX_BLOCKERS + 1)
    )
    if hold is not None:
        # A terminal per-host collector bundle on another VPS owns a different
        # native Compose instance. Exclusion leaves that history unresolved and
        # does not contact the host. Shared central/DNS/Telegram remain global.
        query = query.where(~and_(
            jobs.c.kind == _MONITORING_HOST, jobs.c.host_id.is_not(None),
            jobs.c.host_id.not_in((hold.primaryVpsId, hold.recovery.vpsId)),
            jobs.c.status.is_not(None), jobs.c.status.in_(_HISTORICAL),
        ))
    if lock and connection.dialect.name == 'postgresql':
        query = query.with_for_update()
    return list(connection.execute(query).mappings())


def reject_blockers(blockers):
    if blockers:
        details = ', '.join(
            f"{row['id']} ({row['host_id']}, {row['kind']}, {row['status']}, attempt {row['fence']})"
            for row in blockers[:10]
        )
        suffix = ' and other jobs' if len(blockers) > 10 else ''
        raise DomainError(
            'conflict',
            f'DNS, monitoring, collector or journal maintenance operations lack settled native outcomes: {details}{suffix}',
        )


def stage_storage_recovery(connection, zone_id, *, held=False, inspection=None):
    """Called under the placement lock in the same transaction as the zone CAS."""
    from platform_backend.modules.vps.repository import settings

    if not held:
        reject_blockers(admission_blockers(connection))
    # Keep the policy outside the strictly validated zone JSON so older readers
    # can continue to serve status and telemetry during a component rollout.
    policy = json.dumps({'monitoringHostFenceFloor': inspection.fence,
                         'monitoringHostInstance': inspection.instanceId}) if inspection else 'true'
    connection.execute(insert(settings).values(key=_KEY_PREFIX + zone_id, value=policy))


def monitoring_attempt(row, zone_id):
    """Only historical monitoring-host tasks targeting this exact zone qualify."""
    if (row['kind'] != _MONITORING_HOST or row['status'] not in _HISTORICAL
            or type(row['fence']) is not int or not 1 <= row['fence'] < 1000000):
        return None
    try:
        request = json.loads(row['input'])
    except (ValueError, TypeError):
        return None
    if not isinstance(request, dict) or request.get('zoneId') != zone_id:
        return None
    generation = request.get('generation')
    if type(generation) is not int or not 1 <= generation <= (2**63 - 1) // 1000000 - 1:
        return None
    return generation * 1000000 + row['fence']


def hold_status(connection, zone_id, hold):
    return {
        'hold': hold.model_dump(mode='json', exclude={'inspectWitness': {'authoritySha256'}}),
        'blockers': [{
            'operationId': row['id'], 'vpsId': row['host_id'], 'kind': row['kind'],
            'status': row['status'], 'lastAttempt': row['fence'],
            'nativeFence': monitoring_attempt(row, zone_id),
        } for row in admission_blockers(connection, hold)],
    }


def monitoring_instance(zone_id, host_id):
    return 'obs-mon-host-' + hashlib.sha256((zone_id + host_id).encode()).hexdigest()[:24]


def claim_snapshot(zone_id, rows):
    return [(row['id'], row['status'], row['fence'], row['updated_at'], monitoring_attempt(row, zone_id))
            for row in rows]


def authority_digest(authority):
    return hashlib.sha256(json.dumps(authority, separators=(',', ':')).encode()).hexdigest()


def held_inspect_claims(connection, zone_id, hold, *, lock=False):
    blockers = admission_blockers(connection, hold, lock=lock)
    if not blockers or len(blockers) > MAX_BLOCKERS or any(
        row['host_id'] not in (hold.primaryVpsId, hold.recovery.vpsId) or monitoring_attempt(row, zone_id) is None
        for row in blockers
    ):
        raise DomainError('conflict', 'A successor requires exact historical monitoring claims on the held sites')
    primary = [row for row in blockers if row['host_id'] == hold.primaryVpsId]
    if not primary:
        raise DomainError('conflict', 'Only a held primary with historical claims can receive a successor inspection')
    return primary, [row for row in blockers if row['host_id'] == hold.recovery.vpsId]


def save_inspect_intent(connection, store, zone_id, hold, request, actor):
    from platform_backend.modules.vps.repository import audit

    primary, recovery = held_inspect_claims(connection, zone_id, hold, lock=True)
    claims = claim_snapshot(zone_id, primary)
    recovery_claims = claim_snapshot(zone_id, recovery)
    prior_witness_plan(connection, zone_id, hold, request.recoveryHostProofs, recovery, lock=True)
    now = time.time()
    if not hold.createdAt <= request.observedAt <= now or now - request.observedAt > MAX_WITNESS_AGE:
        raise DomainError('conflict', 'The pinned instance observation must be fresh and follow the hold')
    max_claim = max(row[-1] for row in claims)
    if request.nativeFence // 1000000 > max_claim // 1000000:
        raise DomainError('conflict', 'The observed fence is beyond the held claim generations')
    authority = witness_authority(connection, hold.primaryVpsId, lock=True)
    if authority is None:
        raise DomainError('conflict', 'The held primary has no active agent enrollment')
    fence = max(request.nativeFence, max_claim) + 1
    instance = monitoring_instance(zone_id, hold.primaryVpsId)
    task = 'dt_' + hashlib.sha256(f'{hold.id}:{instance}:{fence}'.encode()).hexdigest()[:48]
    job = store.enqueue(hold.primaryVpsId, INSPECT_WITNESS_KIND, {
        'zoneId': zone_id, 'holdId': hold.id, 'instanceId': instance, 'taskId': task, 'nativeFence': fence,
    }, hold.id, connection=connection, actor=actor if actor.session_id else None)
    inspection = HeldInspectWitness(operationId=job['id'], taskId=task, instanceId=instance,
                                    fence=fence, request=request, claims=claims, recoveryClaims=recovery_claims,
                                    authoritySha256=authority_digest(authority))
    store_hold(connection, zone_id, hold.model_copy(update={'inspectWitness': inspection}))
    audit(store, hold.primaryVpsId, 'observability.recovery-hold.inspect-requested', actor=actor.user_id,
          operation_id=job['id'], details={'zoneId': zone_id, 'holdId': hold.id,
              'taskId': task, 'instanceId': instance, 'nativeFence': fence,
              'claims': claims, 'recoveryClaims': recovery_claims,
              'evidenceSha256': request.evidenceSha256}, connection=connection)
    return inspection


def witness_authority(connection, host_id, *, lock=False):
    from platform_backend.modules.vps.repository import hosts
    from platform_backend.modules.vps.state_repository import agents

    query = select(hosts.c.mesh_ip, hosts.c.public, hosts.c.credential, agents.c.id,
                   agents.c.remote_identity, agents.c.credential_generation).join(
        agents, agents.c.host_id == hosts.c.id,
    ).where(hosts.c.id == host_id, hosts.c.status == 'ready', agents.c.remote_identity.is_not(None),
            agents.c.status != 'revoked', agents.c.desired_status != 'revoked')
    if lock and connection.dialect.name == 'postgresql':
        query = query.with_for_update(of=(hosts, agents))
    result = connection.execute(query).one_or_none()
    return tuple(result) if result is not None else None


def inspect_plan(connection, zone_id, hold, *, lock=False, require_completion=False):
    from platform_backend.modules.vps.repository import jobs

    witness = hold.inspectWitness
    primary, recovery = held_inspect_claims(connection, zone_id, hold, lock=lock)
    if (witness is None or claim_snapshot(zone_id, primary) != witness.claims
            or claim_snapshot(zone_id, recovery) != witness.recoveryClaims):
        raise DomainError('conflict', 'Held monitoring claims have changed')
    query = select(jobs).where(
        jobs.c.id == witness.operationId, jobs.c.host_id == hold.primaryVpsId, jobs.c.kind == INSPECT_WITNESS_KIND,
    )
    if lock and connection.dialect.name == 'postgresql':
        query = query.with_for_update()
    job = connection.execute(query).mappings().one_or_none()
    expected = {'zoneId': zone_id, 'holdId': hold.id, 'instanceId': witness.instanceId,
                'taskId': witness.taskId, 'nativeFence': witness.fence}
    if (job is None or not job['fence'] or json.loads(job['input']) != expected
            or witness.instanceId != monitoring_instance(zone_id, hold.primaryVpsId)):
        raise DomainError('conflict', 'No claimed operation matches the held inspection')
    if require_completion:
        now = time.time()
        result = json.loads(job['result'] or '{}')
        if (job['status'] != 'succeeded' or not witness.request.observedAt <= job['updated_at'] <= now
                or now - job['updated_at'] > MAX_WITNESS_AGE
                or result != {'nativeTaskId': witness.taskId, 'plannedFence': witness.fence,
                              'receiptStatus': 'succeeded',
                              'workerScope': sorted((hold.primaryVpsId, hold.recovery.vpsId))}):
            raise DomainError('conflict', 'A recent successful inspection from the exact scoped worker is required')
    authority = witness_authority(connection, hold.primaryVpsId, lock=lock)
    if authority is None or authority_digest(authority) != witness.authoritySha256:
        raise DomainError('conflict', 'The held primary agent enrollment changed after inspection intent')
    return NativeWitness(hold.primaryVpsId, witness.taskId, witness.request.agentBootId, authority,
                         tuple(witness.claims), job['updated_at'] if require_completion else witness.operationId,
                         witness.fence, witness.instanceId)


def witness_plan(connection, zone_id, hold, proofs, *, lock=False):
    """Validate complete site-local coverage before any receipt read or activation."""
    if hold.inspectWitness is not None:
        inspected = inspect_plan(connection, zone_id, hold, lock=lock, require_completion=True)
        return [inspected, *recovery_witness_plan(connection, zone_id, hold, proofs, lock=lock)]
    return prior_witness_plan(connection, zone_id, hold, proofs,
                              admission_blockers(connection, hold, lock=lock), lock=lock)


def recovery_witness_plan(connection, zone_id, hold, proofs, *, lock=False):
    _, blockers = held_inspect_claims(connection, zone_id, hold, lock=lock)
    def anchors(items):
        return {(proof.witnessOperationId, frozenset((claim.operationId, claim.lastAttempt)
                 for claim in proof.blockers)) for proof in items}

    if anchors(proofs) != anchors(hold.inspectWitness.request.recoveryHostProofs):
        raise DomainError('conflict', 'Recovery proof must cover the exact held recovery claims and witness')
    return prior_witness_plan(connection, zone_id, hold, proofs, blockers, lock=lock)


def prior_witness_plan(connection, zone_id, hold, proofs, blockers, *, lock=False):
    from platform_backend.modules.vps.repository import jobs

    if len(blockers) > MAX_BLOCKERS or any(monitoring_attempt(row, zone_id) is None for row in blockers):
        reject_blockers(blockers)
    remaining = {row['id']: row for row in blockers}
    plan = []
    now = time.time()
    for proof in proofs:
        covered = [remaining.pop(entry.operationId, None) for entry in proof.blockers]
        if (any(row is None for row in covered)
                or any(row['fence'] != entry.lastAttempt for row, entry in zip(covered, proof.blockers))
                or not hold.createdAt <= proof.observedAt <= now
                or now - proof.observedAt > MAX_WITNESS_AGE):
            raise DomainError('conflict', 'Monitoring exclusion evidence is stale or does not match all claims')
        host_id = covered[0]['host_id']
        witness_query = select(jobs).where(
            jobs.c.id == proof.witnessOperationId, jobs.c.host_id == host_id, jobs.c.status == 'succeeded',
        )
        if lock and connection.dialect.name == 'postgresql':
            witness_query = witness_query.with_for_update()
        witness = connection.execute(witness_query).mappings().one_or_none()
        if witness is None or any(row['host_id'] != host_id for row in covered):
            raise DomainError('conflict', 'Monitoring witness is not on the same host')
        witness_fence = monitoring_attempt(witness, zone_id)
        instance = monitoring_instance(zone_id, host_id)
        if (witness_fence is None or witness_fence > proof.nativeFence
                or any(witness_fence <= monitoring_attempt(row, zone_id) for row in covered)):
            raise DomainError('conflict', 'Monitoring witness must strictly fence every covered attempt')
        try:
            result = json.loads(witness['result'] or '{}')
        except ValueError:
            result = None
        if (not isinstance(result, dict) or result.get('instanceId') != instance
                or result.get('zoneId') != zone_id or result.get('generation') != witness_fence // 1000000):
            raise DomainError('conflict', 'Monitoring witness has no completed same-instance apply')
        task = 'dt_' + hashlib.sha256(
            (witness['id'] + 'apply-monitoring' + instance + str(witness['fence'])).encode(),
        ).hexdigest()[:48]
        authority = witness_authority(connection, host_id, lock=lock)
        if authority is None:
            raise DomainError('conflict', 'Monitoring witness requires an existing active enrollment')
        admitted = tuple((row['id'], row['status'], row['fence'], row['updated_at'], monitoring_attempt(row, zone_id))
                         for row in covered)
        plan.append(NativeWitness(host_id, task, proof.agentBootId, authority, admitted, witness['updated_at']))
    reject_blockers(list(remaining.values()))
    return plan


def require_fresh_inspection(hold):
    now = time.time()
    observed = hold.inspectWitness.request.observedAt
    if not hold.createdAt <= observed <= now or now - observed > MAX_WITNESS_AGE:
        raise DomainError('conflict', 'The pinned instance observation is stale; reconcile the held floor explicitly')


@contextmanager
def witness_connection(store, witness, *, checkpoint=lambda: None):
    """Use only the canonical enrolled mesh listener, with authority at each send."""
    import httpx

    def request(method, path, *, payload=None, allow_missing=False):
        checkpoint()
        body = bytearray()
        with store.engine.begin() as connection:
            if connection.dialect.name == 'sqlite':
                connection.exec_driver_sql('BEGIN IMMEDIATE')
            # Keep only this host and enrollment stable across the actual
            # credential-bearing request. Never hold the placement lock for I/O.
            if witness_authority(connection, witness.host_id, lock=True) != witness.authority:
                raise DomainError('conflict', 'Monitoring witness enrollment changed before receipt read')
            with client.stream(method, origin + path, json=payload) as response:
                if allow_missing and response.status_code == 404:
                    return None
                response.raise_for_status()
                for block in response.iter_bytes(chunk_size=4096):
                    if len(body) + len(block) > 4096:
                        raise ValueError('Witness response exceeds the metadata limit')
                    body.extend(block)
        return json.loads(body)

    mesh_ip, public, credential, _, identity, credential_generation = witness.authority
    try:
        ip = ipaddress.IPv4Address(mesh_ip)
        endpoint = urlsplit(json.loads(public)['agentUrl'])
        if (not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified
                or ip.is_reserved or ip.is_multicast
                or endpoint.scheme != 'http' or endpoint.hostname != str(ip) or endpoint.port != AGENT_PORT
                or endpoint.username or endpoint.password or endpoint.path not in ('', '/')
                or endpoint.query or endpoint.fragment):
            raise ValueError('Witness requires a direct mesh endpoint')
        origin = f'http://{ip}:{AGENT_PORT}'
        token = store.decrypt(credential)['agent_token']
        with httpx.Client(timeout=5, trust_env=False, follow_redirects=False,
                          headers={'Authorization': 'Bearer ' + token, 'Accept-Encoding': 'identity'}) as client:
            before = request('GET', '/v1/identity')
            if (not isinstance(before, dict) or before.get('identity') != identity
                    or before.get('bootId') != witness.boot_id or before.get('credentialGeneration') != credential_generation
                    or before.get('status') != 'ready'):
                raise ValueError('Witness agent identity changed')
            yield request
            if before != request('GET', '/v1/identity'):
                raise ValueError('Witness agent identity changed')
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise DomainError('unavailable', 'Existing monitoring witness receipt is unavailable') from None


def inspect_receipt_ready(receipt):
    services = receipt.get('result', {}).get('services') if isinstance(receipt.get('result'), dict) else None
    return (isinstance(services, list) and len(services) == 2 and all(
        isinstance(service, dict) and service.get('state') == 'running' for service in services
    ) and {service.get('service') for service in services} == {'logs', 'metrics'})


def verify_native_witnesses(store, plan, *, checkpoint=lambda: None):
    """GET only existing succeeded tasks on hosts approved by the hold."""
    for witness in plan:
        with witness_connection(store, witness, checkpoint=checkpoint) as request:
            receipt = request('GET', '/v1/data/tasks/' + witness.task)
        if (not isinstance(receipt, dict) or receipt.get('taskId') != witness.task
                or receipt.get('status') != 'succeeded' or not isinstance(receipt.get('result'), dict)):
            raise DomainError('conflict', 'Monitoring witness has no successful native receipt')
        if witness.fence is None and receipt['result'].get('applied') is not True:
            raise DomainError('conflict', 'Monitoring witness has no successful native apply receipt')
        if witness.fence is not None and not inspect_receipt_ready(receipt):
            raise DomainError('conflict', 'Held inspection did not confirm both monitoring services running')


def require_native_monitoring_writable(connection, zone_id):
    lock_placement(connection)
    if storage_recovery_only(connection, zone_id):
        raise DomainError('conflict', 'Native monitoring is held during storage-only recovery')


def staged_operation(zone_id=None):
    result = {'superseded': True, 'reason': 'storage-recovery-only'}
    if zone_id is not None:
        result['zoneId'] = zone_id
    return result
