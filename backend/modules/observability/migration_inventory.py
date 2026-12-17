"""Pure metadata inventory: every installed or retained observability consumer.

No network/agent calls are permitted here; caller supplies its SQL transaction.
Publication baselines and source engine bytes are captured later in preflight.
"""
import hashlib
import json
import re
import math
from datetime import datetime
from sqlalchemy import select
from platform_backend.modules.vps.repository import jobs, settings
from platform_backend.modules.traffic.repository import pools
from .repository import zones, deployments, collectors, grafana_port
from .monitoring_repository import monitoring, telegram_sites
from .models import MonitoringConfiguration


def entry(kind, key, label, payload):
    return {'id': kind + ':' + key, 'kind': kind, 'label': label,
        'method': 'dedicated-infrastructure', 'blockers': [], 'payload': payload}


def parsed(value):
    try:
        result = json.loads(value or '{}')
        return result if isinstance(result, dict) else None
    except (ValueError, TypeError):
        return None


def retired(connection, source, instance, job, *, evaluator=None):
    if evaluator is None:
        raw = connection.scalar(select(settings.c.value).where(settings.c.key == 'observability-retired-collector:' + source))
        marker = parsed(raw)
        archives = (marker or {}).get('archives', {})
        archive = archives.get(instance) if isinstance(archives, dict) else None
        if not marker or marker.get('status') != 'retired' or not isinstance(archive, dict) or archive.get('drainProof') not in ('stopped-empty-v1', 'pinned-replay-v1'):
            return False
    else:
        zone, site = evaluator
        raw = connection.scalar(select(settings.c.value).where(settings.c.key == 'observability-retired-evaluator:' + zone + ':' + site + ':' + source))
        marker = parsed(raw)
        if not marker or marker.get('sourceStopped') is not True or marker.get('targetReady') is not True or marker.get('instanceId') != instance:
            return False
        archive = marker.get('archive')
        if not isinstance(archive, dict):
            return False
    if (not isinstance(archive.get('targetVpsId'), str) or archive.get('targetVpsId') in ('', source) or archive.get('instanceId') != instance
            or type(archive.get('size')) is not int or archive['size'] <= 0
            or not isinstance(archive.get('sha256'), str) or not re.fullmatch(r'[a-f0-9]{64}', archive['sha256'])
            or type(archive.get('retiredAt')) not in (int, float)):
        return False
    try:
        created = job['created_at']
        if isinstance(created, (int, float)):
            stamp = float(created)
        else:
            when = datetime.fromisoformat(created)
            if when.tzinfo is None:
                return False
            stamp = when.timestamp()
    except (ValueError, TypeError):
        return False
    return math.isfinite(stamp) and math.isfinite(archive['retiredAt']) and 0 < stamp <= archive['retiredAt']


def append_host_inventory(snapshot, connection, source):
    infrastructure = snapshot.setdefault('infrastructure', [])
    zone_rows = {row['id']: json.loads(row['payload']) for row in connection.execute(select(zones)).mappings()}
    monitors = {row['zone_id']: MonitoringConfiguration.model_validate_json(row['payload']) for row in connection.execute(select(monitoring.c.zone_id, monitoring.c.payload)).mappings()}
    records = [dict(row) for row in connection.execute(select(deployments).where(deployments.c.host_id == source)).mappings()]
    by_zone = {}
    for row in records:
        by_zone.setdefault(row['zone_id'], []).append(row)
    observed_zones = set(by_zone) | {zone_id for zone_id, zone in zone_rows.items()
        if any(zone.get(site) and zone[site]['vpsId'] == source for site in ('primary', 'recovery'))}
    existing = {part['id'] for part in infrastructure}
    for zone_id in sorted(observed_zones):
        zone = zone_rows[zone_id]
        identity = 'observability:' + zone_id
        if identity not in existing:
            infrastructure.append(entry('observability', zone_id, zone['name'], {'zone': zone,
                'sourceNativeInstanceIds': [zone_id + '-' + row['site'] for row in by_zone.get(zone_id, [])]}))
            existing.add(identity)
    for row in connection.execute(select(collectors).where(collectors.c.host_id == source)).mappings():
        consumer = {'kind': 'observability-collector', 'zoneId': row['zone_id'],
            'hostId': source, 'generation': row['generation'], 'enabled': bool(row['enabled'])}
        native = 'obs-host-' + hashlib.sha256((row['zone_id'] + ':' + source).encode()).hexdigest()[:24]
        identity = 'observability-collector:' + row['zone_id'] + ':' + source
        if identity not in existing:
            infrastructure.append(entry('observability-collector', row['zone_id'] + ':' + source,
                'Host collector / ' + row['zone_id'], {'consumer': consumer, 'zoneId': row['zone_id'],
                    'hostId': source, 'sourceNativeInstanceIds': [native]}))
            existing.add(identity)
    # Native host-monitoring roots have no catalog row. A claimed historical
    # job is authoritative evidence of possible state even after API refs move.
    found = set()
    history = connection.execute(select(jobs).where(jobs.c.host_id == source,
        jobs.c.kind == 'observability.monitoring-host', jobs.c.fence > 0)
        .order_by(jobs.c.created_at.desc(), jobs.c.id.desc())).mappings()
    for job in history:
        request, result = parsed(job['input']), parsed(job['result'])
        if request is None or result is None:
            infrastructure.append(entry('observability-history', job['id'], 'Malformed native observability history', {'hostId': source, 'operationId': job['id']}))
            infrastructure[-1]['blockers'].append('Claimed observability history is malformed; inspect its native outcome before migration')
            continue
        zone_id = request.get('zoneId')
        if not isinstance(zone_id, str) or zone_id not in zone_rows:
            part = entry('observability-history', job['id'], 'Unowned claimed observability history', {'hostId': source, 'operationId': job['id']})
            part['blockers'].append('Claimed host monitoring has no known zone; inspect native state')
            infrastructure.append(part)
            continue
        if zone_id in found or result.get('superseded'):
            continue
        found.add(zone_id)
        native = 'obs-mon-host-' + hashlib.sha256((zone_id + source).encode()).hexdigest()[:24]
        if retired(connection, source, native, job):
            continue
        identity = 'observability-host-monitoring:' + zone_id + ':' + source
        if identity not in existing:
            consumer = {'kind': 'observability-host-monitoring', 'zoneId': zone_id, 'hostId': source,
                'operationId': job['id'], 'generation': request.get('generation')}
            infrastructure.append(entry('observability-host-monitoring', zone_id + ':' + source,
                'Host monitoring / ' + zone_id, {'consumer': consumer, 'zoneId': zone_id, 'hostId': source,
                    'sourceNativeInstanceIds': [native]}))
            existing.add(identity)
    historical = {}
    for job in connection.execute(select(jobs).where(jobs.c.host_id == source,
            jobs.c.kind == 'observability.monitoring', jobs.c.fence > 0)).mappings():
        request, result = parsed(job['input']), parsed(job['result'])
        if request is None or result is None:
            part = entry('observability-history', job['id'], 'Malformed native evaluator history', {'hostId': source, 'operationId': job['id']})
            part['blockers'].append('Claimed evaluator history is malformed; inspect native state')
            infrastructure.append(part)
            continue
        zone_id = request.get('zoneId')
        if not isinstance(zone_id, str) or zone_id not in monitors:
            part = entry('observability-history', job['id'], 'Unowned claimed evaluator history', {'hostId': source, 'operationId': job['id']})
            part['blockers'].append('Claimed evaluator has no known zone; inspect native state')
            infrastructure.append(part)
            continue
        if not result.get('superseded'):
            instance = result.get('instanceId')
            if instance == 'obs-mon-' + zone_id:
                if not retired(connection, source, instance, job, evaluator=(zone_id, 'primary')):
                    historical.setdefault(zone_id, set()).add('primary')
            elif instance == 'obs-mon-' + zone_id + '-recovery':
                if not retired(connection, source, instance, job, evaluator=(zone_id, 'recovery')):
                    historical.setdefault(zone_id, set()).add('recovery')
    for zone_id, config in monitors.items():
        declared = telegram_sites(connection, config)
        candidates = {(host, site) for host, site in declared.items() if host == source}
        candidates.update((source, site) for site in historical.get(zone_id, set()))
        for host, site in sorted(candidates):
            if host != source:
                continue
            identity = 'monitoring:' + zone_id + ':' + site
            if identity in existing:
                continue
            native = 'obs-mon-' + zone_id + ('-recovery' if site == 'recovery' else '')
            part = entry('monitoring', zone_id + ':' + site, 'Evaluator / ' + zone_id + ' / ' + site,
                {'configuration': config.model_dump(mode='json'), 'site': site, 'zone': zone_rows[zone_id],
                    'sourceNativeInstanceIds': [native]})
            if declared.get(source) != site:
                part['blockers'].append('Historical evaluator has no current placement owner; retain/archive before retirement')
            infrastructure.append(part)
            existing.add(identity)
    # Coalesce only exact protected Grafana references. Mixed pools retain a
    # blocker for every source backend owned by another domain/application.
    matches = {}
    for row in records:
        config = monitors.get(row['zone_id'])
        if config and config.platformProjectId:
            matches[(config.platformProjectId, grafana_port(row['id']))] = row['zone_id']
    owned = {}
    for row in connection.execute(select(pools)).mappings():
        pool = json.loads(row['payload'])
        spec = pool.get('spec', pool)
        source_backends, grafana = set(), set()
        for backend in spec['backends']:
            source_replicas = [r for r in backend['replicas'] if r['vpsId'] == source]
            matched = 0
            for replica in backend['replicas']:
                if replica['vpsId'] != source:
                    continue
                source_backends.add(backend['id'])
                zone_id = matches.get((backend['projectId'], replica['port']))
                if backend['id'] == 'grafana' and zone_id:
                    matched += 1
                    for part in infrastructure:
                        if part['id'] == 'observability:' + zone_id:
                            part['payload'].setdefault('publicationCandidates', []).append({
                                'poolId': row['id'], 'backendId': backend['id'], 'replicaId': replica['id'],
                                'projectId': backend['projectId'], 'port': replica['port']})
            if source_replicas and matched == len(source_replicas):
                grafana.add(backend['id'])
        if grafana:
            owned[row['id']] = (source_backends, grafana)
    remaining = []
    for part in snapshot.get('workloads', []):
        binding = owned.get(part['payload'].get('poolId')) if part['kind'] == 'traffic-backend' else None
        if binding:
            source_backends, grafana = binding
            unresolved = source_backends - grafana
            if not unresolved:
                continue
            part['payload']['grafanaManagedBackendIds'] = sorted(grafana)
            part['payload']['remainingBackendIds'] = sorted(unresolved)
        remaining.append(part)
    snapshot['workloads'] = remaining
    return snapshot
