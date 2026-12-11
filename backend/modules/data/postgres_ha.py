"""Atomic metadata adoption after an explicitly fenced retained PG HA move.

No native actions are queued. The offline coordinator owns writer fencing, final
WAL replay, promotion and actual DCS/streaming verification. This transaction
checks its own PostgreSQL identity and preserves existing resources and secrets.
"""

import hashlib
from ipaddress import IPv4Address, IPv4Network
import json
import math
import re

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictFloat, model_validator
from sqlalchemy import select

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from platform_backend.modules.secrets.repository import SecretRecords
from .infra_repository import public_job
from .models import InfrastructureJob, NodeAssignment
from .postgres_relocation import digest
from .repository import infra_jobs, now


class RetainedHAMember(NodeAssignment):
    model_config = ConfigDict(extra='forbid', revalidate_instances='always')
    id: str = Field(pattern=r'^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$')
    instanceId: str = Field(pattern=r'^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$')
    port: StrictInt
    revision: StrictInt
    cpu: StrictFloat
    memoryBytes: StrictInt
    diskBytes: StrictInt


class RetainedPostgresHA(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, revalidate_instances='always')
    operationId: str = Field(pattern=r'^dij_[a-f0-9]{32}$')
    clusterId: str = Field(min_length=1, max_length=128)
    clusterRevision: StrictInt = Field(ge=1)
    clusterGeneration: StrictInt = Field(ge=0, lt=(2**63 - 1) // 1000000 - 1)
    nodeId: str = Field(min_length=1, max_length=128)
    instanceId: str = Field(min_length=1, max_length=128)
    nodeHash: str = Field(pattern=r'^[a-f0-9]{64}$')
    connectionHashes: dict[str, str] = Field(min_length=1, max_length=256)
    resourceHashes: dict[str, str] = Field(min_length=1, max_length=256)
    assignments: list[RetainedHAMember] = Field(min_length=3, max_length=3)
    credentialRef: str = Field(min_length=1, max_length=256)
    sourceCredentialVersion: StrictInt = Field(ge=1)
    credentialVersion: StrictInt = Field(ge=1)
    systemIdentifier: str = Field(pattern=r'^[1-9][0-9]{0,19}$')
    sourceTimeline: StrictInt = Field(ge=1, lt=2**32)
    promotedTimeline: StrictInt = Field(ge=2, lt=2**32)
    frozenProofHash: str = Field(pattern=r'^[a-f0-9]{64}$')

    @model_validator(mode='after')
    def valid_plan(self):
        if int(self.systemIdentifier) >= 2**64 or self.promotedTimeline <= self.sourceTimeline or self.credentialVersion < self.sourceCredentialVersion:
            raise ValueError('Invalid retained PostgreSQL promotion or credential versions')
        for values in (self.connectionHashes, self.resourceHashes):
            if any(not re.fullmatch(r'[a-f0-9]{64}', value) for value in values.values()):
                raise ValueError('Expected exact frozen metadata hashes')
        for key in ('id', 'vpsId', 'address', 'instanceId'):
            if len({getattr(n, key) for n in self.assignments}) != 3:
                raise ValueError('HA assignments require distinct nodes, VPS, addresses and runtime roots')
        if [n.memberRole for n in self.assignments] != ['data', 'data', 'witness']:
            raise ValueError('Assignments must be ordered primary data, standby data, DCS witness')
        if self.assignments[0].id != self.nodeId or self.assignments[0].instanceId != self.instanceId:
            raise ValueError('Retain the original node and instance identity on the promoted primary')
        if self.assignments[0].port != self.assignments[1].port:
            raise ValueError('Data proxies require the same port for fallback hosts')
        for node in self.assignments:
            address = IPv4Address(node.address)
            if (not any(address in IPv4Network(c) for c in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))
                    or not 28000 <= node.port < 58000 or (node.port - 28000) % 32
                    or node.revision < 1 or node.clusterId != self.clusterId
                    or node.state != 'reserved' or node.healthy is not None or node.observedRole is not None or node.observedAt is not None
                    or not math.isfinite(node.cpu) or not 0 < node.cpu <= 64
                    or node.memoryBytes < 134217728 or node.diskBytes < 1073741824):
                raise ValueError('Invalid explicit retained HA assignment')
        return self


def _target_row(connection):
    if connection.dialect.name != 'postgresql':
        raise DomainError('unavailable', 'Retained HA adoption requires the actual promoted PostgreSQL')
    return connection.exec_driver_sql(
        'SELECT pg_catalog.pg_is_in_recovery(),system_identifier::text,timeline_id,'
        'pg_catalog.current_database(),pg_catalog.host(pg_catalog.inet_server_addr()),pg_catalog.inet_server_port() '
        'FROM pg_catalog.pg_control_system(),pg_catalog.pg_control_checkpoint()').one()


def _verify_target(connection, plan):
    row = _target_row(connection)
    primary = plan.assignments[0]
    if row[0] is not False or row[1] != plan.systemIdentifier or row[2] != plan.promotedTimeline or row[4:] != (primary.address, primary.port):
        raise DomainError('conflict', 'Connected PostgreSQL has not proved the planned retained HA primary')
    return row[3]


def _verify_receipt_target(connection, plan):
    """A matching completed receipt survives a legitimate later HA election."""
    row = _target_row(connection)
    members = {(n.address, n.port) for n in plan.assignments if n.memberRole == 'data'}
    if (row[0] is not False or row[1] != plan.systemIdentifier
            or row[2] < plan.promotedTimeline or row[4:] not in members):
        raise DomainError('conflict', 'Connected PostgreSQL does not belong to this completed HA adoption')
    return row[3]


def _internal_resource(records, cluster_id, database):
    internal = [r for r in records.catalog.all('resources')
        if r.platformInternal and r.kind == 'postgresql-database' and r.name == database]
    if len(internal) != 1 or internal[0].clusterId != cluster_id:
        raise DomainError('conflict', 'Connected database is not the assigned internal control resource')


def _credentials(service, connection, plan):
    """Use the already-held catalog connection; never reveal or rotate a secret."""
    records = SecretRecords(connection)
    secret = records.one(plan.credentialRef)
    if secret.status != 'active' or secret.currentVersion != plan.credentialVersion:
        raise DomainError('revision_mismatch', 'PostgreSQL credential version changed')
    storage = EncryptedSecretStorage(service.store.config, service.store.cipher)
    values = []
    for version in (plan.sourceCredentialVersion, plan.credentialVersion):
        metadata, ciphertext = records.encrypted(plan.credentialRef, version)
        try:
            value = json.loads(storage.decrypt(secret.id, version, metadata.keyId, ciphertext))
        except (ValueError, TypeError):
            raise DomainError('conflict', 'Expected the existing managed PostgreSQL credential structure') from None
        if not isinstance(value, dict):
            raise DomainError('conflict', 'Expected managed PostgreSQL credentials')
        values.append(value)
    old, current = values
    # Existing fields remain byte-identical. Missing HA fields and a certificate
    # bundle may be added by the separately audited secret update beforehand.
    if any(value is not None and current.get(key) != value for key, value in old.items() if key != 'certificates'):
        raise DomainError('conflict', 'Existing PostgreSQL credentials must be preserved')
    password = old.get('postgresPassword') or old.get('password')
    if (not isinstance(password, str) or not password or current.get('postgresPassword') != password
            or current.get('password') != password or current.get('user') != old.get('user', 'postgres')
            or not all(isinstance(current.get(key), str) and current[key] for key in ('replicationPassword', 'patroniPassword'))):
        raise DomainError('conflict', 'HA credentials must preserve the existing PostgreSQL login')
    certificates = current.get('certificates')
    if (not isinstance(certificates, dict) or not isinstance(certificates.get('nodes'), dict)
            or set(certificates['nodes']) != {n.address for n in plan.assignments}
            or not isinstance(certificates.get('ca'), str) or not certificates['ca']
            or any(not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k] for k in ('cert', 'key')) for item in certificates['nodes'].values())):
        raise DomainError('conflict', 'HA credential certificates do not match the retained members')


def placement_hash(node):
    return digest(node.model_dump(mode='json', exclude={'revision', 'updatedAt', 'observedAt', 'observedRole', 'healthy'}))


def _current(cluster, nodes, connections, resources, request):
    return (cluster.kind == 'postgresql' and cluster.management == 'managed' and cluster.profile == 'ha'
        and {n.id: placement_hash(n) for n in nodes} == request['adoptedNodes']
        and {c.id: digest(c) for c in connections} == request['adoptedConnections']
        and {r.id: digest(r) for r in resources} == request['resources']
        and [b.model_dump(mode='json') for b in cluster.bindings] == request['bindings'])


def adopt(service, principal, plan, key):
    # model_dump also defeats model_copy bypasses in nested NodeAssignment.
    raw = plan.model_dump() if isinstance(plan, BaseModel) else plan
    plan = RetainedPostgresHA.model_validate(raw)
    principal.require('data.placement.approve')
    if not isinstance(key, str) or not 1 <= len(key) <= 128:
        raise DomainError('invalid_input', 'An explicit Idempotency-Key is required')
    fingerprint, idem = digest(plan), hashlib.sha256((principal.user_id + ':' + key).encode()).hexdigest()
    with service.repository.transaction() as records:
        cluster = service._visible(principal, records, plan.clusterId, 'data.cluster.manage')
        resources = [r for r in records.catalog.all('resources') if r.clusterId == plan.clusterId]
        nodes = records.all('nodes', cluster_id=cluster.id)
        connections = [c for c in records.catalog.all('connections') if c.clusterId == cluster.id]
        old = records.by_key(idem)
        by_id = records.connection.execute(select(infra_jobs.c.payload).where(infra_jobs.c.id == plan.operationId)).scalar_one_or_none()
        if old or by_id:
            receipt = old or json.loads(by_id)
            if (receipt.get('id') != plan.operationId or receipt.get('idem') != idem or receipt.get('digest') != fingerprint
                    or receipt.get('actorId') != principal.user_id or receipt.get('status') != 'succeeded' or receipt.get('action') != 'apply'):
                raise DomainError('conflict', 'Adoption operation or idempotency key belongs to another request')
            request = service.store.decrypt(receipt['request'])
            if request.get('kind') != 'retained-postgres-ha' or request.get('planHash') != fingerprint:
                raise DomainError('conflict', 'Existing receipt is not this retained HA adoption')
            database = _verify_receipt_target(records.connection, plan)
            _internal_resource(records, plan.clusterId, database)
            return {'operation': public_job(receipt), 'alreadyApplied': True, 'current': _current(cluster, nodes, connections, resources, request)}
        database = _verify_target(records.connection, plan)
        _internal_resource(records, plan.clusterId, database)
        if (cluster.kind != 'postgresql' or cluster.engine != 'postgresql' or cluster.management != 'managed'
                or cluster.profile != 'single' or cluster.phase not in ('ready', 'degraded')
                or cluster.revision != plan.clusterRevision or cluster.generation != plan.clusterGeneration
                or not cluster.adminConnectionId or cluster.adminConnectionId not in plan.connectionHashes):
            raise DomainError('revision_mismatch', 'Managed PostgreSQL changed since writer freeze')
        if len(nodes) != 1 or nodes[0].id != plan.nodeId or nodes[0].instanceId != plan.instanceId or digest(nodes[0]) != plan.nodeHash:
            raise DomainError('revision_mismatch', 'Frozen source PostgreSQL node changed')
        original = nodes[0]
        primary, standby, witness = plan.assignments
        if original.memberRole != 'data' or original.vpsId == primary.vpsId or witness.vpsId != original.vpsId or witness.instanceId == original.instanceId:
            raise DomainError('conflict', 'Retire the source PG root and use a distinct witness runtime')
        if primary.revision != original.revision or any(n.revision != 1 for n in (standby, witness)):
            raise DomainError('revision_mismatch', 'Retained and new HA member revisions differ')
        if {c.id: digest(c) for c in connections} != plan.connectionHashes or {r.id: digest(r) for r in resources} != plan.resourceHashes:
            raise DomainError('revision_mismatch', 'Frozen PostgreSQL connections or resources changed')
        if any(c.host != original.address or c.port != original.port or c.fallbackHosts for c in connections):
            raise DomainError('conflict', 'Unexpected source connection placement')
        admin = next(c for c in connections if c.id == cluster.adminConnectionId)
        if admin.purpose != 'administration' or admin.credentialRef != plan.credentialRef:
            raise DomainError('conflict', 'Existing administration credential must be retained')
        _credentials(service, records.connection, plan)
        pending = records.jobs(statuses=['queued', 'running', 'outcome-unknown'], cluster_id=cluster.id)
        if any(j['action'] != 'observe' or j['generation'] > plan.clusterGeneration for j in pending):
            raise DomainError('conflict', 'Another infrastructure mutation is not complete')
        if pending:
            principal.require('data.infra.cancel')
        all_nodes = records.all('nodes')
        others = [n for n in all_nodes if n.clusterId != cluster.id]
        for node in plan.assignments:
            if any(n.id == node.id or n.instanceId == node.instanceId or n.vpsId == node.vpsId and abs(n.port - node.port) < 32 for n in others):
                raise DomainError('conflict', 'A retained HA node identity or port block is already reserved')
            host = service.store.host(node.vpsId, connection=records.connection)
            if not host or host['status'] != 'ready' or host['mesh_ip'] != node.address:
                raise DomainError('conflict', 'HA member VPS identity or mesh changed')
            public = json.loads(host['public'])
            zone = (public.get('labels') or {}).get('zone') or (public.get('region') or {}).get('code', 'unknown')
            if zone != node.zone or not service._capacity(host, others, {'cpu': node.cpu, 'memoryBytes': node.memoryBytes, 'diskBytes': node.diskBytes}):
                raise DomainError('conflict', 'HA member zone or fresh capacity changed')
        timestamp, generation = now(), cluster.generation + 1
        adopted_nodes = []
        for node in plan.assignments:
            value = node.model_copy(update={'revision': original.revision + 1 if node.id == original.id else 1,
                'createdAt': original.createdAt if node.id == original.id else timestamp, 'updatedAt': timestamp,
                'state': 'running', 'healthy': None, 'observedRole': None, 'observedAt': None})
            records.save('nodes', value, new=node.id != original.id)
            adopted_nodes.append(value)
        adopted_connections = []
        for connection in connections:
            value = connection.model_copy(update={'host': primary.address, 'fallbackHosts': [standby.address], 'port': primary.port + 10,
                'revision': connection.revision + 1, 'updatedAt': timestamp, 'status': 'unchecked', 'lastCheckedAt': None})
            records.catalog.save('connections', value); adopted_connections.append(value)
        records.catalog.save('clusters', cluster.model_copy(update={'profile': 'ha', 'phase': 'degraded', 'lastObservedAt': None,
            'revision': cluster.revision + 1, 'generation': generation, 'updatedAt': timestamp}))
        job = InfrastructureJob(id=plan.operationId, revision=1, createdAt=timestamp, updatedAt=timestamp,
            clusterId=cluster.id, actorId=principal.user_id, action='apply', status='succeeded',
            requestedAt=timestamp, finishedAt=timestamp, generation=generation)
        request = {'jobId': plan.operationId, 'kind': 'retained-postgres-ha', 'planHash': fingerprint,
            'frozenProofHash': plan.frozenProofHash, 'credentialRef': plan.credentialRef,
            'credentialVersion': plan.credentialVersion, 'sourceCredentialVersion': plan.sourceCredentialVersion,
            'adoptedNodes': {n.id: placement_hash(n) for n in adopted_nodes}, 'adoptedConnections': {c.id: digest(c) for c in adopted_connections},
            'resources': plan.resourceHashes, 'bindings': [b.model_dump(mode='json') for b in cluster.bindings]}
        receipt = {**job.model_dump(mode='json'), 'idem': idem, 'digest': fingerprint, 'request': service.store.encrypt(request)}
        for old in pending:
            old.update(status='cancelled', finishedAt=timestamp.isoformat(), updatedAt=timestamp.isoformat(),
                revision=old['revision'] + 1, owner=None, lease=0, fence=old.get('fence', 0) + 1,
                error='Observation superseded by retained PostgreSQL HA adoption')
            records.save_job(old)
            records.catalog.event(principal.user_id, cluster.id, 'infra.observe.superseded', old['id'])
        records.save_job(receipt, new=True)
        records.catalog.event(principal.user_id, cluster.id, 'infra.retained-postgres-ha-adopted', plan.operationId)
        return {'operation': public_job(receipt), 'alreadyApplied': False, 'current': True}
