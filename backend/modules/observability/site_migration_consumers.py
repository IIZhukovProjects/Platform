"""Frozen known native consumers: endpoint refresh and completion proof."""
import hashlib
import json
from types import SimpleNamespace
from sqlalchemy import select, update
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.repository import jobs
from .repository import collectors
from .monitoring_repository import MonitoringRepository
from .site_migration_capacity import reservation, require_new_fence


def plan(runtime, zone, source, target):
    found = {}
    with runtime.store.engine.connect() as c:
        for row in c.execute(select(collectors).where(collectors.c.zone_id == zone['id'], collectors.c.enabled == 1)).mappings():
            if row['host_id'] not in (source, target):
                found[('observability.collector', row['host_id'])] = dict(row)
        for job in c.execute(select(jobs).where(jobs.c.kind == 'observability.monitoring-host', jobs.c.fence > 0).order_by(jobs.c.created_at.desc())).mappings():
            try:
                request, result = json.loads(job['input']), json.loads(job['result'] or '{}')
                if not isinstance(request, dict) or not isinstance(result, dict):
                    raise ValueError()
            except (ValueError, TypeError):
                raise DomainError('conflict', 'Claimed monitoring consumer history is malformed') from None
            key = ('observability.monitoring-host', job['host_id'])
            if request.get('zoneId') == zone['id'] and not result.get('superseded') and job['host_id'] != source and key not in found:
                found[key] = {'generation': request.get('generation'), 'job_id': job['id']}
    result = []
    config = MonitoringRepository(runtime.store).get(zone['id'])
    for (kind, host_id), record in found.items():
        host, job = runtime.store.host(host_id), runtime.store.get_job(record['job_id'])
        if not host or host['status'] != 'ready' or not host['mesh_ip'] or not job or job['status'] != 'succeeded':
            raise DomainError('conflict', 'Settle existing observability consumer before migration')
        prefix, seed = ('obs-host-', zone['id'] + ':' + host_id) if kind == 'observability.collector' else ('obs-mon-host-', zone['id'] + host_id)
        instance = prefix + hashlib.sha256(seed.encode()).hexdigest()[:24]
        measured = reservation(runtime.store, SimpleNamespace(vpsId=host_id, instanceId=instance))
        generation = record['generation'] + 1 if kind == 'observability.collector' else (config.hostCollectorGeneration or config.generation) + 1
        require_new_fence(measured.get('currentFence'), generation)
        result.append({'currentFence': measured['currentFence'], 'nativeGeneration': generation, 'kind': kind, 'vpsId': host_id, 'meshIp': host['mesh_ip'], 'instanceId': instance,
            'generation': record['generation'], 'jobId': record['job_id'], 'imageProof': measured['imageProof']})
    return result


def refresh(runtime, zone, parent, step, transfer, proofs):
    state = step.setdefault('consumerRefresh', {})
    monitor = MonitoringRepository(runtime.store)
    config = monitor.get(zone['id'])
    from platform_vps_worker.monitoring import catalog_digest
    catalog = monitor.catalog(zone['id']) if config else None
    for proof in proofs:
        key = proof['kind'] + ':' + proof['vpsId']
        if key in state:
            continue
        host = runtime.store.host(proof['vpsId'])
        if not host or host['status'] != 'ready' or host['mesh_ip'] != proof['meshIp']:
            raise DomainError('revision_mismatch', 'Approved consumer placement changed')
        with runtime.store.engine.begin() as c:
            runtime.parent_authority(c, parent['id'], parent['sourceVpsId'], parent['targetVpsId'])
            if proof['kind'] == 'observability.collector':
                row = c.execute(select(collectors).where(collectors.c.host_id == proof['vpsId']).with_for_update()).mappings().one()
                prior = runtime.store.get_job(row['job_id'])
                if prior and json.loads(prior['input']).get('migrationId') == transfer:
                    state[key] = prior['id']
                    continue
                if row['zone_id'] != zone['id'] or row['generation'] != proof['generation'] or row['job_id'] != proof['jobId'] or not row['enabled']:
                    raise DomainError('revision_mismatch', 'Approved collector catalog changed')
                request = {'zoneId': zone['id'], 'vpsId': proof['vpsId'], 'generation': row['generation'] + 1, 'enabled': True, 'requestedBy': 'service:control', 'migrationId': transfer}
                job = runtime.store.enqueue(proof['vpsId'], proof['kind'], request, transfer + ':' + key, connection=c)
                c.execute(update(collectors).where(collectors.c.host_id == proof['vpsId']).values(generation=request['generation'], job_id=job['id']))
            else:
                if config is None:
                    raise DomainError('conflict', 'Monitoring consumer lost its configuration')
                request = {'zoneId': zone['id'], 'generation': config.hostCollectorGeneration or config.generation, 'catalog': catalog_digest(catalog), 'migrationId': transfer}
                job = runtime.store.enqueue(proof['vpsId'], proof['kind'], request, transfer + ':' + key, connection=c)
            state[key] = job['id']
    return complete(runtime.store, state.values())


def complete(store, identities):
    ready = True
    for identity in identities:
        job = store.get_job(identity)
        if not job or job['status'] in ('failed', 'needs_attention', 'cancelled'):
            raise DomainError('conflict', 'Consumer endpoint refresh requires recovery')
        if job['status'] != 'succeeded':
            ready = False
        elif json.loads(job['result'] or '{}').get('superseded'):
            raise DomainError('conflict', 'Consumer endpoint refresh was superseded')
    return ready
