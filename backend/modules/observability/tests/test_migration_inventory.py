import json
import hashlib
import time
from sqlalchemy import insert, select, update
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.vps.repository import jobs, settings
from platform_backend.modules.observability.repository import collectors, deployments, zones, grafana_port
from platform_backend.modules.observability.monitoring_repository import monitoring
from platform_backend.modules.observability.migration_inventory import append_host_inventory
from platform_backend.modules.traffic.repository import pools
from .test_storage_recovery import setup_zone


def test_inventory_includes_disabled_collector_and_claimed_host_history(store):
    _, zone, _, _ = setup_zone(store)
    job = store.enqueue('vps_one', 'observability.monitoring-host', {'zoneId': zone.id, 'generation': 1}, 'history')
    with store.engine.begin() as c:
        c.execute(insert(collectors).values(host_id='vps_one', zone_id=zone.id, generation=1, enabled=0, job_id=None))
        c.execute(update(jobs).where(jobs.c.id == job['id']).values(fence=1, status='succeeded'))
        result = append_host_inventory({'workloads': [], 'infrastructure': [], 'excluded': []}, c, 'vps_one')
    by_kind = {item['kind']: item for item in result['infrastructure']}
    assert {'observability', 'observability-collector', 'observability-host-monitoring'} <= set(by_kind)
    assert by_kind['observability-collector']['payload']['consumer']['enabled'] is False
    assert by_kind['observability-host-monitoring']['payload']['sourceNativeInstanceIds'][0].startswith('obs-mon-host-')


def test_recovery_evaluator_inventory_uses_its_distinct_native_root(store):
    _, zone, recovery, _ = setup_zone(store)
    value = zone.model_dump(mode='json')
    value.update(recovery=recovery.model_dump(mode='json'), ingestionMode='available-site')
    with store.engine.begin() as c:
        c.execute(update(zones).where(zones.c.id == zone.id).values(payload=json.dumps(value)))
        result = append_host_inventory({'workloads': [], 'infrastructure': [], 'excluded': []}, c, recovery.vpsId)
    item = next(item for item in result['infrastructure'] if item['kind'] == 'monitoring')
    assert item['payload']['site'] == 'recovery'
    assert item['payload']['sourceNativeInstanceIds'] == ['obs-mon-' + zone.id + '-recovery']


def test_grafana_classification_preserves_unrelated_backend_and_partial_replica(store):
    _, zone, _, monitor = setup_zone(store)
    project = 'prj_' + '1' * 32
    configuration = monitor.get(zone.id).model_copy(update={'platformProjectId': project})
    with store.engine.begin() as c:
        c.execute(update(monitoring).where(monitoring.c.zone_id == zone.id).values(payload=configuration.model_dump_json()))
        source = c.execute(select(deployments).where(deployments.c.zone_id == zone.id, deployments.c.site == 'primary')).mappings().one()
        for key, extra in [('only', []), ('mixed', [{'id': 'other', 'projectId': project, 'replicas': [{'id': 'o', 'vpsId': 'vps_one', 'port': 8080}]}]), ('partial', [])]:
            replicas = [{'id': 'g', 'vpsId': 'vps_one', 'port': grafana_port(source['id'])}]
            if key == 'partial':
                replicas.append({'id': 'unknown', 'vpsId': 'vps_one', 'port': 18080})
            backends = [{'id': 'grafana', 'projectId': project, 'replicas': replicas}, *extra]
            c.execute(insert(pools).values(id=key, revision=1, payload=json.dumps({'spec': {'backends': backends}})))
        work = [{'id': key, 'kind': 'traffic-backend', 'payload': {'poolId': key}, 'blockers': ['unmanaged']} for key in ('only', 'mixed', 'partial')]
        result = append_host_inventory({'workloads': work, 'infrastructure': [], 'excluded': []}, c, 'vps_one')
    assert {item['payload']['poolId'] for item in result['workloads']} == {'mixed', 'partial'}
    mixed = next(item for item in result['workloads'] if item['payload']['poolId'] == 'mixed')
    assert mixed['payload']['remainingBackendIds'] == ['other']


def test_verified_retired_host_history_does_not_reappear(store):
    _, zone, _, _ = setup_zone(store)
    job = store.enqueue('vps_one', 'observability.monitoring-host', {'zoneId': zone.id, 'generation': 1}, 'old')
    native = 'obs-mon-host-' + hashlib.sha256((zone.id + 'vps_one').encode()).hexdigest()[:24]
    archive = {'drainProof': 'pinned-replay-v1', 'instanceId': native, 'targetVpsId': 'vps_two', 'size': 100, 'sha256': 'a' * 64, 'retiredAt': time.time() + 10}
    with store.engine.begin() as c:
        c.execute(update(jobs).where(jobs.c.id == job['id']).values(fence=1, status='succeeded'))
        c.execute(insert(settings).values(key='observability-retired-collector:vps_one', value=json.dumps({'status': 'retired', 'archives': {native: archive}})))
        result = append_host_inventory({'workloads': [], 'infrastructure': []}, c, 'vps_one')
        assert not any(i['kind'] == 'observability-host-monitoring' for i in result['infrastructure'])
        archive['drainProof'] = 'unproven'
        c.execute(update(settings).where(settings.c.key == 'observability-retired-collector:vps_one').values(value=json.dumps({'status': 'retired', 'archives': {native: archive}})))
        result = append_host_inventory({'workloads': [], 'infrastructure': []}, c, 'vps_one')
        assert any(i['kind'] == 'observability-host-monitoring' for i in result['infrastructure'])


def test_malformed_claimed_history_fails_closed(store):
    _, zone, _, _ = setup_zone(store)
    job = store.enqueue('vps_one', 'observability.monitoring-host', {'zoneId': zone.id}, 'malformed')
    with store.engine.begin() as c:
        c.execute(update(jobs).where(jobs.c.id == job['id']).values(fence=1, input='[]', result='null'))
        result = append_host_inventory({'workloads': [], 'infrastructure': []}, c, 'vps_one')
    assert any(i['kind'] == 'observability-history' and i['blockers'] for i in result['infrastructure'])
