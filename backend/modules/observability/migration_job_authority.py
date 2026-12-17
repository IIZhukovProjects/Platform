"""Validate every effect of a parent-owned observability worker job."""
import json
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.repository import hosts

KINDS = frozenset({'observability.deploy', 'observability.monitoring',
    'observability.monitoring-host', 'observability.collector', 'observability.migration-dns'})


def item_zone(item):
    payload = item['payload']
    return payload.get('zoneId') or payload.get('zone', {}).get('id') or payload.get('configuration', {}).get('zoneId') or payload.get('consumer', {}).get('zoneId')


def require_vps_migration_job(connection, job):
    from platform_backend.modules.vps import migration_state
    from platform_backend.modules.vps.migration_authority import current_migration, require_parent, require_zone_authority
    request = json.loads(job['input']) if isinstance(job['input'], str) else job['input']
    if not isinstance(request, dict):
        raise DomainError('forbidden', 'Invalid observability migration job input')
    identity = request.get('_migrationId')
    zone_id = request.get('zoneId')
    if not identity:
        if current_migration() is not None:
            raise DomainError('forbidden', 'Observability job has no parent binding')
        if job['kind'] in KINDS:
            require_zone_authority(connection, zone_id)
        return None
    if job['kind'] not in KINDS or not isinstance(identity, str) or not isinstance(zone_id, str):
        raise DomainError('forbidden', 'Unsupported parent-owned observability job')
    if current_migration() not in (None, identity):
        raise DomainError('forbidden', 'Observability migration context differs from job binding')
    row = connection.execute(select(migration_state.operations).where(migration_state.operations.c.id == identity)).mappings().first()
    if row is None:
        raise DomainError('conflict', 'Observability migration parent no longer exists')
    plan = require_parent(connection, identity, row['source'], row['target'])
    if plan['pipeline'] != 'infrastructure':
        raise DomainError('forbidden', 'Observability job requires an infrastructure migration')
    items = [item for item in plan['items'] if item_zone(item) == zone_id
        and item['kind'] in ('observability', 'monitoring', 'observability-collector', 'observability-host-monitoring')]
    if not items:
        raise DomainError('forbidden', 'Observability zone is outside the approved migration')
    actor = job.get('actor_user_id')
    if actor is not None and actor != row['actor']:
        raise DomainError('forbidden', 'Observability job actor differs from its parent')
    host = job['host_id']
    if job['kind'] == 'observability.migration-dns':
        grants = [item['payload'].get('dnsPublication') for item in items if item['kind'] == 'observability']
        grant = next((value for value in grants if value and value['hubId'] == host and request.get('publication') == value), None)
        if grant is None:
            raise DomainError('forbidden', 'DNS job differs from the exact approved zone publication')
        from platform_backend.modules.vps.state_repository import agents
        agent = connection.execute(select(agents).where(agents.c.host_id == host)).mappings().first()
        node = connection.execute(select(hosts).where(hosts.c.id == host)).mappings().first()
        if (not agent or agent['remote_identity'] != grant['agentIdentity'] or agent['status'] != 'ready'
                or not node or node['status'] != 'ready' or node['mesh_ip'] != grant['hubMeshIp']
                or json.loads(node['public']).get('migrationId') not in (None, identity)):
            raise DomainError('conflict', 'Approved DNS hub identity changed')
        return identity
    if host in (row['source'], row['target']):
        return identity
    for item in items:
        if item['kind'] != 'observability':
            continue
        for peer in [*item['payload'].get('peerProofs', []), *item['payload'].get('collectorProofs', [])]:
            if peer.get('kind') and peer['kind'] != job['kind']:
                continue
            if peer['vpsId'] != host or (job['kind'] == 'observability.deploy' and request.get('site') != peer.get('site')):
                continue
            node = connection.execute(select(hosts).where(hosts.c.id == host)).mappings().first()
            if node and node['status'] == 'ready' and node['mesh_ip'] == peer['meshIp'] and json.loads(node['public']).get('migrationId') in (None, identity):
                return identity
    raise DomainError('forbidden', 'Observability worker host is outside the approved source, target and peer set')
