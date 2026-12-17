"""Drain source embedded queues and consolidate a same-zone target collector."""
import hashlib
import time
from types import SimpleNamespace
from sqlalchemy import select, delete
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.repository import audit
from .repository import CollectorRepository, collectors, ingestion_port, metrics_sidecar_port
from .site_migration_capacity import reservation
from . import recovery_staging


class SiteCollectors:
    def __init__(self, runtime):
        self.runtime, self.store = runtime, runtime.store

    def plan(self, zone, source, target):
        source_estimate = self.runtime.reservation(zone, source)
        if source_estimate['embeddedCollectorPresent'] and not source_estimate['embeddedReplaySupported']:
            raise DomainError('conflict', 'Embedded source collector needs a supported lossless replay profile')
        result = {'sourceEmbeddedCollectorReplay': source_estimate['embeddedCollectorPresent']}
        row = CollectorRepository(self.store).get(target)
        if row:
            if row['zone_id'] != zone['id']:
                raise DomainError('conflict', 'Destination collector belongs to another observability zone')
            job = self.store.get_job(row['job_id']) if row['job_id'] else None
            if not job or job['status'] != 'succeeded':
                raise DomainError('conflict', 'Destination collector requires a settled native operation')
            identity = 'obs-host-' + hashlib.sha256((zone['id'] + ':' + target).encode()).hexdigest()[:24]
            estimate = reservation(self.store, SimpleNamespace(instanceId=identity, vpsId=target))
            from .site_migration_capacity import require_new_fence
            require_new_fence(estimate['currentFence'], row['generation'] + 1)
            if 'observability-source-retirement-v1' not in self.runtime.capabilities(target):
                raise DomainError('unavailable', 'Upgrade destination agent for exact collector consolidation retirement')
            if not estimate['replaySupported']:
                raise DomainError('conflict', 'Destination collector needs a supported same-zone replay profile')
            result['targetCollectorConsolidation'] = {**row, 'instanceId': identity,
                'archiveDiskBudget': estimate['dataBytes'] * 2 + 256 * 1024**2, 'imageProof': estimate['imageProof']}
        return result

    def source(self, zone, parent, step, transfer):
        """Keep old site ingestion alive until all embedded accepted data drains."""
        state = step.setdefault('embeddedCollector', {'phase': 'prepare'})
        if state['phase'] == 'complete':
            return True
        native, generation = self.runtime.transport, self.runtime.generation(zone)
        node = self.runtime.node(zone, parent['sourceVpsId'])
        ident = transfer + '_embedded'
        if state['phase'] == 'prepare':
            result = native.task(node, 'prepare-observability-retirement', {'snapshotId': ident, 'embedded': True, 'expectedImages': self.runtime.source_image_proof['services']}, ident, generation)
            if result is None:
                return False
            if result.get('prepared') is not True or result.get('snapshot', {}).get('snapshotId') != ident:
                raise DomainError('conflict', 'Embedded collector recovery archive is not proven')
            state.update(snapshot=result['snapshot'], phase='relay')
        elif state['phase'] == 'relay':
            proof = native.relay(node, SimpleNamespace(vpsId=parent['targetVpsId']), state['snapshot'], state)
            if proof is None:
                return False
            state['phase'] = 'start'
            state['targetArchiveRetained'] = True
        elif state['phase'] == 'start':
            result = native.task(node, 'start-observability-retirement', {}, ident, generation)
            if result is None:
                return False
            if result.get('replaying') is not True:
                raise DomainError('conflict', 'Embedded collector replay did not start')
            state['phase'] = 'prove'
        elif state['phase'] == 'prove':
            result = native.task(node, 'prove-observability-retirement', {}, ident + ':proof:' + str(int(time.time() // 3)), generation)
            if result is None or result.get('drained') is False:
                return False
            if not all(result.get(k) is True for k in ('drained', 'stopped', 'otelQueueEmpty')):
                raise DomainError('conflict', 'Embedded collector accepted data has not drained')
            state.update(phase='complete', sourceArchiveRetained=True)
        return state['phase'] == 'complete'

    def target(self, zone, parent, step, transfer, baseline):
        """Only after the new site is live: replay old target queues to its mesh."""
        state = step.setdefault('targetCollector', {'phase': 'prepare'})
        if state['phase'] == 'complete':
            return True
        native, target = self.runtime.transport, parent['targetVpsId']
        node = SimpleNamespace(instanceId=baseline['instanceId'], vpsId=target)
        generation, ident = baseline['generation'] + 1, transfer + '_target_collector'
        current = CollectorRepository(self.store).get(target)
        if state['phase'] != 'remove' and current != {k: v for k, v in baseline.items() if k not in ('instanceId', 'archiveDiskBudget', 'imageProof')}:
            raise DomainError('revision_mismatch', 'Destination collector changed after planning')
        if state['phase'] == 'prepare':
            record = self.runtime.record(zone, parent['sourceVpsId'], adopted=True)
            old = self.store.host(parent['sourceVpsId'])['mesh_ip']
            new = self.store.host(target)['mesh_ip']
            endpoint_map = {f'http://{old}:{ingestion_port(record["id"])}': f'http://{new}:{ingestion_port(record["id"])}',
                f'http://{old}:{metrics_sidecar_port(record["id"])}/v1/metrics': f'http://{new}:{metrics_sidecar_port(record["id"])}/v1/metrics'}
            result = native.task(node, 'prepare-observability-retirement', {'snapshotId': ident, 'endpointMap': endpoint_map, 'expectedImages': baseline['imageProof']['services']}, ident, generation)
            if result is None:
                return False
            if result.get('prepared') is not True or result.get('snapshot', {}).get('snapshotId') != ident:
                raise DomainError('conflict', 'Destination collector recovery archive is not proven')
            state.update(snapshot=result['snapshot'], targetArchiveRetained=True, phase='start')
        elif state['phase'] == 'start':
            result = native.task(node, 'start-observability-retirement', {}, ident, generation)
            if result is None:
                return False
            if result.get('replaying') is not True:
                raise DomainError('conflict', 'Destination collector replay did not start')
            state['phase'] = 'prove'
        elif state['phase'] == 'prove':
            result = native.task(node, 'prove-observability-retirement', {}, ident + ':proof:' + str(int(time.time() // 3)), generation)
            if result is None or result.get('drained') is False:
                return False
            if not all(result.get(k) is True for k in ('drained', 'stopped', 'otelQueueEmpty', 'alloyWalEmpty')):
                raise DomainError('conflict', 'Destination collector queue is not drained')
            if result.get('sourceInstanceId') != node.instanceId or not result.get('sourceContainers'):
                raise DomainError('conflict', 'Drained target collector ownership proof is missing')
            state.update(sourceContainers=result['sourceContainers'], phase='remove-containers')
        elif state['phase'] == 'remove-containers':
            result = native.task(node, 'retire-observability-source', {'containers': state['sourceContainers']}, ident + ':retire', generation)
            if result is None:
                return False
            if result.get('retired') is not True:
                raise DomainError('conflict', 'Destination collector stopped containers were not retired')
            state.update(phase='remove', sourceContainersRetired=True)
        elif state['phase'] == 'remove':
            with self.store.engine.begin() as c:
                recovery_staging.lock_placement(c)
                self.runtime.parent_authority(c, parent['id'], parent['sourceVpsId'], target)
                row = c.execute(select(collectors).where(collectors.c.host_id == target)).mappings().first()
                if row and dict(row) != {k: v for k, v in baseline.items() if k not in ('instanceId', 'archiveDiskBudget', 'imageProof')}:
                    raise DomainError('revision_mismatch', 'Destination collector changed before consolidation')
                c.execute(delete(collectors).where(collectors.c.host_id == target))
                audit(self.store, target, 'observability.collector.consolidated', operation_id=parent['id'],
                    details={'zoneId': zone['id'], 'snapshotId': ident}, connection=c)
            state['phase'] = 'complete'
        return state['phase'] == 'complete'
