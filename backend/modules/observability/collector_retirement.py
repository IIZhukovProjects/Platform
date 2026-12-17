"""Retire a source-host collector, preserving its archive on the target.

Only a native drain receipt permits catalog retirement. This adapter does not
start the old host identity on the target or touch its ordinary collector.
"""
import hashlib
import json
import time
from types import SimpleNamespace
from sqlalchemy import select, insert, update, delete
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.repository import settings, audit
from .repository import CollectorRepository, collectors
from .monitoring_repository import MonitoringRepository
from .site_migration_native import NativeSiteTransfer
from .site_migration_capacity import reservation, check_capacity
from . import recovery_staging

PREFIX = 'observability-retired-collector:'
CAPABILITY = 'observability-collector-retirement-v1'


def retiring(connection, host):
    return connection.scalar(select(settings.c.key).where(settings.c.key == PREFIX + host)) is not None


def host_retiring(store, host):
    with store.engine.connect() as c:
        return retiring(c, host)


class _CollectorRetirementExecution:
    def __init__(self, store, authority):
        self.store, self.authority = store, authority
        self.parent = None
        self.native = NativeSiteTransfer(store, self.check)

    def check(self):
        with self.store.engine.begin() as c:
            self.authority(c, self.parent['id'], self.parent['sourceVpsId'], self.parent['targetVpsId'])

    def node(self, item, source):
        value = item['payload']
        zone = value['zoneId']
        kind = value['consumer']['kind']
        if kind == 'observability-collector':
            record = CollectorRepository(self.store).get(source)
            if record is None:
                raise DomainError('conflict', 'Source collector catalog reference is missing')
            ident = 'obs-host-' + hashlib.sha256((zone + ':' + source).encode()).hexdigest()[:24]
            return SimpleNamespace(instanceId=ident, vpsId=source), record['generation'] + 1
        if kind == 'observability-host-monitoring':
            config = MonitoringRepository(self.store).get(zone)
            if config is None:
                raise DomainError('conflict', 'Source monitoring configuration is missing')
            ident = 'obs-mon-host-' + hashlib.sha256((zone + source).encode()).hexdigest()[:24]
            return SimpleNamespace(instanceId=ident, vpsId=source), (config.hostCollectorGeneration or config.generation) + 1
        raise DomainError('conflict', 'Unknown source collector retirement profile')

    def preflight(self, actor, item, source, target):
        actor.require('observability.zone.manage')
        actor.require('vps.command')
        node, planned_generation = self.node(item, source['id'])
        self.native.check = lambda: None
        try:
            source_features = self.native.capabilities(source['id'])
            for host in (source, target):
                if CAPABILITY not in self.native.capabilities(host['id']):
                    return ['Upgrade VPS agents for collector retirement']
            if 'observability-source-retirement-v1' not in source_features:
                return ['Upgrade source VPS agent for exact stopped-container retirement']
            estimate = reservation(self.store, node)
            from .site_migration_capacity import require_new_fence
            require_new_fence(estimate['currentFence'], planned_generation)
        except DomainError as exc:
            return [str(exc)]
        finally:
            self.native.check = self.check
        item['payload']['reservation'] = {'cpu': 0.25, 'memory': 64 * 1024**2,
            'disk': estimate['disk'], 'dataBytes': estimate['dataBytes']}
        item['payload']['sourceProofs'] = {'imageProof': estimate['imageProof']}
        # The current native proof covers a known idle profile only. Existing
        # WAL/cursors are preserved and never declared drained by file size.
        item['payload']['replay'] = estimate['replaySupported'] and 'observability-collector-replay-v1' in source_features
        if (estimate['entries'] or estimate['running']) and not item['payload']['replay']:
            return ['Source collector WAL/cursors require a supported pinned replay profile']
        return []

    def advance(self, actor, item, parent, step):
        actor.require('observability.zone.manage')
        actor.require('vps.command')
        self.parent = parent
        self.check()
        source, target = parent['sourceVpsId'], parent['targetVpsId']
        zone = item['payload']['zoneId']
        phase = step.get('retirementPhase', 'prepare' if item['payload'].get('replay') else 'drain')
        if phase == 'complete':
            return True
        # Freeze the logical source identity/generation in the durable receipt;
        # after catalog retirement there is intentionally no source row to read.
        if 'instanceId' not in step:
            node, generation = self.node(item, source)
            step.update(instanceId=node.instanceId, nativeGeneration=generation)
        node = SimpleNamespace(instanceId=step['instanceId'], vpsId=source)
        generation = step['nativeGeneration']
        transfer = 'obs_ret_' + hashlib.sha256((parent['id'] + item['id']).encode()).hexdigest()[:32]
        if phase in ('drain', 'prepare'):
            planned = item['payload'].get('reservation')
            if planned is None:
                raise DomainError('conflict', 'Collector archive reservation is missing; replan')
            check_capacity(self.store, target, planned)
            with self.store.engine.begin() as c:
                recovery_staging.lock_placement(c)
                self.authority(c, parent['id'], source, target)
                raw = c.scalar(select(settings.c.value).where(settings.c.key == PREFIX + source))
                if raw and json.loads(raw)['parent'] != parent['id']:
                    raise DomainError('conflict', 'Source collector already belongs to another retirement')
                if not raw:
                    c.execute(insert(settings).values(key=PREFIX + source, value=json.dumps({'parent': parent['id'], 'zoneId': zone, 'status': 'retiring'})))
            if phase == 'prepare':
                prepared = self.native.task(node, 'prepare-observability-retirement', {'snapshotId': transfer, 'expectedImages': item['payload']['sourceProofs']['imageProof']['services']}, transfer, generation)
                if prepared is None:
                    return False
                snapshot = prepared.get('snapshot', {})
                if not prepared.get('prepared') or snapshot.get('snapshotId') != transfer or not snapshot.get('sha256') or not snapshot.get('size'):
                    raise DomainError('conflict', 'Collector replay archive is not proven')
                step.update(snapshot=snapshot, retirementPhase='relay')
                return False
            proof = self.native.task(node, 'retire-observability-collector', {}, transfer, generation)
            if proof is None:
                return False
            if not all(proof.get(key) is True for key in ('drained', 'stopped', 'otelQueueEmpty', 'alloyWalEmpty')):
                raise DomainError('conflict', 'Source collector drain is not proven')
            step.update(retirementPhase='snapshot', drainProof=proof['proof'])
        elif phase == 'snapshot':
            snapshot = self.native.task(node, 'snapshot-observability-site', {'snapshotId': transfer}, transfer, generation)
            if snapshot is None:
                return False
            if snapshot.get('snapshotId') != transfer or not snapshot.get('sha256') or not snapshot.get('size'):
                raise DomainError('conflict', 'Source collector archive is not proven')
            step.update(snapshot=snapshot, retirementPhase='relay')
        elif phase == 'relay':
            proof = self.native.relay(node, SimpleNamespace(vpsId=target), step['snapshot'], step)
            if proof is None:
                return False
            if proof['sha256'] != step['snapshot']['sha256']:
                raise DomainError('conflict', 'Collector archive checksum mismatch')
            step['retirementPhase'] = 'start-replay' if item['payload'].get('replay') else 'remove-containers'
        elif phase == 'start-replay':
            receipt = self.native.task(node, 'start-observability-retirement', {}, transfer, generation)
            if receipt is None:
                return False
            if receipt.get('replaying') is not True:
                raise DomainError('conflict', 'Collector replay did not start')
            step['retirementPhase'] = 'prove-replay'
        elif phase == 'prove-replay':
            proof = self.native.task(node, 'prove-observability-retirement', {}, transfer + ':proof:' + str(int(time.time() // 3)), generation)
            if proof is None or proof.get('drained') is False:
                return False
            if not all(proof.get(key) is True for key in ('drained', 'stopped', 'otelQueueEmpty', 'alloyWalEmpty')):
                raise DomainError('conflict', 'Collector replay has no verified drain proof')
            if not isinstance(proof.get('sourceContainers'), list) or not proof['sourceContainers'] or proof.get('sourceInstanceId') != node.instanceId:
                raise DomainError('conflict', 'Drained collector source identity proof is missing')
            step['snapshot'].update(sourceInstanceId=proof['sourceInstanceId'], sourceContainers=proof['sourceContainers'])
            step.update(retirementPhase='remove-containers', drainProof=proof['proof'])
        elif phase == 'remove-containers':
            snapshot = step['snapshot']
            if snapshot.get('sourceInstanceId') != node.instanceId or not snapshot.get('sourceContainers'):
                raise DomainError('conflict', 'Exact stopped source container proof is missing')
            receipt = self.native.task(node, 'retire-observability-source', {'containers': snapshot['sourceContainers']}, transfer + ':source-retire', generation)
            if receipt is None:
                return False
            if receipt.get('retired') is not True:
                raise DomainError('conflict', 'Exact stopped source collector containers were not retired')
            step.update(retirementPhase='retire', sourceContainersRetired=True)
        elif phase == 'retire':
            with self.store.engine.begin() as c:
                recovery_staging.lock_placement(c)
                self.authority(c, parent['id'], source, target)
                raw = c.scalar(select(settings.c.value).where(settings.c.key == PREFIX + source))
                marker = json.loads(raw) if raw else None
                if not marker or marker['parent'] != parent['id']:
                    raise DomainError('conflict', 'Source collector retirement marker is missing')
                if item['payload']['consumer']['kind'] == 'observability-collector':
                    row = c.execute(select(collectors).where(collectors.c.host_id == source)).mappings().first()
                    if row and row['generation'] + 1 != generation:
                        raise DomainError('revision_mismatch', 'Source collector changed before retirement')
                    c.execute(delete(collectors).where(collectors.c.host_id == source))
                marker['status'] = 'retired'
                marker.setdefault('archives', {})[node.instanceId] = {**step['snapshot'], 'targetVpsId': target, 'instanceId': node.instanceId, 'drainProof': step['drainProof'], 'retiredAt': time.time()}
                c.execute(update(settings).where(settings.c.key == PREFIX + source).values(value=json.dumps(marker)))
                audit(self.store, source, 'observability.collector.retired', operation_id=parent['id'],
                    details={'zoneId': zone, 'targetVpsId': target, 'snapshotId': transfer}, connection=c)
            step.update(retirementPhase='complete', sourceArchiveRetained=True, targetArchiveRetained=True)
        else:
            raise DomainError('conflict', 'Unknown collector retirement phase')
        return step['retirementPhase'] == 'complete'


class CollectorRetirementProvider:
    """Per-invocation state: planning cannot alter another worker's guards."""
    def __init__(self, store, authority):
        self.store, self.authority = store, authority

    def preflight(self, actor, item, source, target):
        return _CollectorRetirementExecution(self.store, self.authority).preflight(actor, item, source, target)

    def advance(self, actor, item, parent, step):
        return _CollectorRetirementExecution(self.store, self.authority).advance(actor, item, parent, step)
