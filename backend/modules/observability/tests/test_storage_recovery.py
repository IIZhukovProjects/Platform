"""Storage recovery can add a ready replica while leaving the mesh and monitor in place."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from dataclasses import replace
from threading import Event, current_thread
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, insert, select, update

from platform_backend.api.tests.support import api
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.observability import recovery_staging
from platform_backend.modules.observability.dns import RECORDS_KEY, site_dns_name
from platform_backend.modules.observability.monitoring_repository import monitoring, telegram_sites
from platform_backend.modules.observability.repository import CollectorRepository, MonitoringRepository, zones
from platform_backend.modules.observability.zones import ZoneService
from platform_backend.modules.vps.repository import hosts, jobs
from platform_backend.modules.vps.tests.support import store
from platform_vps_worker import monitoring as monitoring_worker, notifications, observability_dns, observability_host

from .test_available_site import ha_zone


ADMIN = Principal('fixture-admin', True)
LEGACY_HOST = 'vps_legacy'


def setup_zone(store):
    repo, zone, recovery = ha_zone(store)
    with store.engine.begin() as connection:
        connection.execute(insert(hosts).values({
            **store.host('vps_one'), 'id': LEGACY_HOST, 'name': 'Legacy fixture',
            'mesh_ip': '10.77.0.9',
        }))
    monitor = MonitoringRepository(store)
    monitor.save(zone.id, LEGACY_HOST, None, 0, 'test-only', '1')
    config = monitor.set_telegram(zone.id, False, 0, ADMIN)
    monitor.telegram_result(zone.id, config.telegramRevision)
    monitor.desired_catalog(zone.id, 'legacy-digest')
    for job in store.list_jobs():
        succeeded(store, job['id'], bundleVersion=22, ingestionMode='two-receipt')
    store.config = replace(store.config, observability_reconcile_vps_ids=frozenset({'vps_one', 'vps_two'}))
    return repo, zone, recovery, monitor


def configure(repo, zone, recovery, *, staged=True, mode='available-site'):
    store = repo.store
    return repo.configure(
        zone.id, recovery, mode, zone.revision,
        {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')},
        storage_recovery_only=staged,
    )


def succeeded(store, identity, **result):
    with store.engine.begin() as connection:
        connection.execute(update(jobs).where(jobs.c.id == identity).values(
            status='succeeded', fence=1, result=json.dumps(result),
        ))


def install_dns_metadata(store, zone):
    config = store.network()
    config.update({
        'hub_host': {'id': 'vps_one'}, 'mesh_hub_ip': '10.77.0.1',
        'host_specs': {'vps_one': {'profile': 'fixture'}},
    })
    primary = site_dns_name(zone.id, 'primary', config)
    config[RECORDS_KEY] = {primary: '10.77.0.1'}
    config['dns_records'] = {primary: '10.77.0.1', 'unrelated.platform.internal': '10.77.0.100'}
    store.save_network(config)
    return config


def test_staged_storage_freezes_monitoring_dns_and_telegram_but_keeps_ip_fallback(api, store, monkeypatch):
    repo, zone, recovery, monitor = setup_zone(store)
    config = install_dns_metadata(store, zone)
    old_operations = [
        store.enqueue('vps_one', observability_dns.KIND, {}, 'queued-dns'),
        store.enqueue('vps_two', monitoring_worker.KIND, {'zoneId': zone.id}, 'queued-monitor'),
        store.enqueue('vps_one', monitoring_worker.HOST_KIND, {'zoneId': zone.id}, 'queued-host-monitor'),
        store.enqueue('vps_one', 'observability.telegram-delivery', {'zoneId': zone.id}, 'queued-telegram'),
    ]
    with store.engine.connect() as connection:
        before = connection.execute(select(monitoring)).mappings().one()

    url = f'/api/v1/observability/zones/{zone.id}'
    supplied = {
        'recovery': recovery.model_dump(), 'ingestionMode': 'available-site', 'storageRecoveryOnly': True,
    }
    assert api.put(url, json={**supplied, 'expectedRevision': 2}).status_code == 412
    assert not recovery_staging.is_staged(store, zone.id)
    response = api.put(url, json={**supplied, 'expectedRevision': 1})
    assert response.status_code == 200 and response.json()['revision'] == 2, response.text
    assert recovery_staging.is_staged(store, zone.id)
    for row in repo.deployment_records(zone.id):
        succeeded(store, row['job_id'], bundleVersion=22, ingestionMode='available-site')

    def unexpected_native(*args, **kwargs):
        pytest.fail('A held mutation reached native execution')

    monkeypatch.setattr(monitoring_worker, 'AgentTasks', unexpected_native)
    monkeypatch.setattr(observability_dns, 'publish_project_dns', unexpected_native)
    monkeypatch.setattr(notifications, 'CommandJob', unexpected_native)
    baseline_ids = {row['id'] for row in store.list_jobs()}
    monitoring_worker.schedule_monitoring(store)
    observability_dns.schedule_dns(store)
    assert {row['id'] for row in store.list_jobs()} == baseline_ids

    dns, central, host, telegram = old_operations
    stopped = [
        observability_dns.publish_observability_dns(store, dns),
        monitoring_worker.apply_monitoring(store, central),
        monitoring_worker.apply_monitoring(store, host, host=True),
        notifications.set_telegram_delivery(store, telegram, client_factory=None),
    ]
    assert all(value['superseded'] and value['reason'] == 'storage-recovery-only' for value in stopped)
    with store.engine.connect() as connection:
        assert connection.execute(select(monitoring)).mappings().one() == before
        assert telegram_sites(connection, monitor.get(zone.id)) == {LEGACY_HOST: 'primary'}
        raw_zone = connection.scalar(select(zones.c.payload).where(zones.c.id == zone.id))
        assert 'storageRecoveryOnly' not in json.loads(raw_zone)
    assert store.network()['dns_records'] == config['dns_records']
    assert store.network()[RECORDS_KEY] == config[RECORDS_KEY]
    assert [s['vpsId'] for s in monitor.catalog(zone.id)['centralSites']] == [LEGACY_HOST]
    assert monitor.get(zone.id).telegramEnabled is False
    assert monitor.desired_catalog(zone.id, 'stale-scheduler-digest') is None
    revision = monitor.get(zone.id).generation
    for edit in (
        lambda: monitor.reconcile(zone.id, revision),
        lambda: monitor.disable(zone.id, revision),
        lambda: monitor.save(zone.id, LEGACY_HOST, None, revision, 'test-only', '1'),
        lambda: monitor.set_telegram(zone.id, True, 1, ADMIN),
    ):
        with pytest.raises(DomainError, match='held during storage-only recovery'):
            edit()
    assert len(repo.fanout_endpoints(zone.id)) == 2
    read = ZoneService(repo, None, store.host, store.get_job, store.decrypt).deployments(ADMIN, zone.id)
    recovery_status = next(item for item in read if item.site == 'recovery')
    assert recovery_status.status == 'succeeded' and recovery_status.dnsName is None
    assert recovery_status.otlpUrl.startswith(f"http://{store.host(recovery.vpsId)['mesh_ip']}:")


def test_ordinary_available_site_keeps_existing_native_monitor_and_dns_behavior(store):
    repo, zone, recovery, monitor = setup_zone(store)
    store.config = replace(store.config, observability_reconcile_vps_ids=None)
    install_dns_metadata(store, zone)
    configure(repo, zone, recovery, staged=False)
    for row in repo.deployment_records(zone.id):
        succeeded(store, row['job_id'], bundleVersion=22, ingestionMode='available-site')
    assert not recovery_staging.is_staged(store)
    assert [site['vpsId'] for site in monitor.catalog(zone.id)['centralSites']] == [LEGACY_HOST, recovery.vpsId]
    observability_dns.schedule_dns(store)
    assert store.has_pending_job(zone.primary.vpsId, observability_dns.KIND)


def test_staging_waits_for_primary_and_validates_recovery_collector_receipt(store):
    repo, zone, recovery, _ = setup_zone(store)
    collectors = CollectorRepository(store)
    collector = collectors.configure(zone.id, recovery.vpsId, True, 0, 'service:control')
    with pytest.raises(DomainError, match='collector has no committed readiness'):
        configure(repo, zone, recovery)
    assert not recovery_staging.is_staged(store, zone.id)
    assert repo.one(zone.id).revision == 1
    primary = repo.deployment_records(zone.id)[0]
    succeeded(store, primary['job_id'], bundleVersion=21)
    succeeded(store, collector['job_id'], enabled=True, bundleVersion=5, fanoutEnabled=False)
    with pytest.raises(DomainError, match='ready primary journal'):
        configure(repo, zone, recovery)
    succeeded(store, primary['job_id'], bundleVersion=22)
    with pytest.raises(DomainError, match='Stage storage-only before adding'):
        configure(repo, zone, recovery, mode='two-receipt')
    assert repo.one(zone.id).revision == 1 and not recovery_staging.is_staged(store, zone.id)
    configure(repo, zone, recovery)
    assert collectors.get(recovery.vpsId) == collector


def test_staged_external_collector_handoff_retains_queue_and_preserves_legacy_drain(store, monkeypatch):
    repo, zone, recovery, monitor = setup_zone(store)
    collectors = CollectorRepository(store)
    collector = collectors.configure(zone.id, recovery.vpsId, True, 0, 'service:control')
    succeeded(store, collector['job_id'], enabled=True, bundleVersion=5, fanoutEnabled=False)
    configure(repo, zone, recovery)
    assert collectors.get(recovery.vpsId) == collector
    monitoring_worker.schedule_monitoring(store)
    assert collectors.get(recovery.vpsId) == collector
    for row in repo.deployment_records(zone.id):
        succeeded(store, row['job_id'], bundleVersion=22, ingestionMode='available-site')
    monitoring_worker.schedule_monitoring(store)
    following = collectors.get(recovery.vpsId)
    assert following['generation'] == collector['generation'] + 1
    assert following['zone_id'] == collector['zone_id'] and following['host_id'] == collector['host_id']
    assert monitor.get(zone.id).catalogDigest == 'legacy-digest'
    assert not [j for j in store.list_jobs() if j['kind'] in (monitoring_worker.KIND, monitoring_worker.HOST_KIND)]

    calls = []

    class Agents:
        def __init__(self, _): pass

        def call(self, node, action, payload, context, step, *, feature=None):
            calls.append((node, action, payload, feature))
            return {'services': [
                {'service': 'host-collector', 'state': 'running'},
                {'service': 'readiness', 'health': 'healthy'},
            ]}

    monkeypatch.setattr(observability_host, 'AgentTasks', Agents)
    result = observability_host.configure_host_collector(store, store.get_job(following['job_id']))
    assert result['fanoutEnabled'] is True
    node, action, payload, feature = calls[0]
    assert node.vpsId == recovery.vpsId and action == 'apply'
    assert feature == 'bundle-group-writable-directories'
    rendered = json.loads(payload['files']['collector.json'])
    assert payload['directories'] == ['volume-host-collector']
    assert rendered['service']['pipelines']['logs/legacy_drain']['exporters'] == ['otlphttp']
    for site in ('primary', 'recovery'):
        assert rendered['exporters']['otlphttp/ha_' + site]['sending_queue']['storage'] == 'file_storage'
    assert all(call[0].instanceId == node.instanceId for call in calls)


def test_manual_recovery_collector_reconcile_uses_placement_and_keeps_queue(api, store, monkeypatch):
    repo, zone, recovery, _ = setup_zone(store)
    collectors = CollectorRepository(store)
    record = collectors.configure(zone.id, recovery.vpsId, True, 0, 'service:control')
    applies = []

    class Agents:
        def __init__(self, _): pass

        def call(self, node, action, payload, context, step, *, feature=None):
            if action == 'apply':
                applies.append((node, payload))
            return {'services': [
                {'service': 'host-collector', 'state': 'running'},
                {'service': 'readiness', 'health': 'healthy'},
            ]}

    monkeypatch.setattr(observability_host, 'AgentTasks', Agents)
    original = observability_host.configure_host_collector(store, store.get_job(record['job_id']))
    succeeded(store, record['job_id'], **original)
    configure(repo, zone, recovery)
    for row in repo.deployment_records(zone.id):
        succeeded(store, row['job_id'], bundleVersion=25, ingestionMode='available-site')

    path = f'/api/v1/observability/zones/{zone.id}/collectors'
    listing = api.get(path)
    assert listing.status_code == 200
    observed, = listing.json()
    assert observed['vpsId'] == recovery.vpsId and observed['enabled'] is True
    before_jobs = {job['id'] for job in store.list_jobs()}
    response = api.put(f'{path}/{recovery.vpsId}', json={'enabled': True, 'generation': observed['generation']})
    assert response.status_code == 200, response.text
    operation = response.json()
    assert operation['generation'] == record['generation'] + 1
    job = store.get_job(operation['operationId'])
    assert {row['id'] for row in store.list_jobs()} - before_jobs == {job['id']}
    assert job['host_id'] == recovery.vpsId and job['kind'] == 'observability.collector'
    result = observability_host.configure_host_collector(store, job)
    assert original['bundleVersion'] == result['bundleVersion'] == 5

    (before_node, before_payload), (after_node, after_payload) = applies
    assert before_node.instanceId == after_node.instanceId
    assert before_payload['directories'] == after_payload['directories'] == ['volume-host-collector']
    before = json.loads(before_payload['files']['compose.json'])['services']['host-collector']
    after = json.loads(after_payload['files']['compose.json'])['services']['host-collector']
    assert before['mem_limit'] == '256m'
    assert after == {**before, 'mem_limit': '512m'}
    old_config = json.loads(before_payload['files']['collector.json'])
    new_config = json.loads(after_payload['files']['collector.json'])
    assert old_config['processors']['memory_limiter'] == new_config['processors']['memory_limiter'] == {
        'check_interval': '1s', 'limit_mib': 192, 'spike_limit_mib': 32,
    }
    assert old_config['extensions'] == new_config['extensions']
    assert old_config['exporters']['otlphttp']['sending_queue'] == new_config['exporters']['otlphttp']['sending_queue']


def test_staged_zone_holds_all_offsite_collector_paths_even_with_wider_worker_scope(store, monkeypatch):
    repo, zone, recovery, _ = setup_zone(store)
    store.config = replace(store.config, observability_reconcile_vps_ids=None)
    collectors = CollectorRepository(store)
    legacy = collectors.configure(zone.id, LEGACY_HOST, True, 0, 'service:control')
    queued = store.get_job(legacy['job_id'])
    configure(repo, zone, recovery)
    before = {job['id'] for job in store.list_jobs()}
    # A default collector and a relay acknowledgement may run independently
    # of the VPS worker's broader scheduling scope.
    assert collectors.ensure_enabled(zone.id, 'offsite-automatic') is None
    with pytest.raises(DomainError, match='outside the storage recovery sites'):
        collectors.configure(zone.id, LEGACY_HOST, False, legacy['generation'], 'service:control')
    with pytest.raises(DomainError, match='outside the storage recovery sites'):
        collectors.configure('another-zone', LEGACY_HOST, True, legacy['generation'], 'service:control')
    with store.engine.begin() as connection:
        connection.exec_driver_sql('BEGIN IMMEDIATE')
        collectors.relay_handoff(LEGACY_HOST, connection)

    monkeypatch.setattr(observability_host, 'AgentTasks', lambda _: pytest.fail('A held collector reached native work'))
    result = observability_host.configure_host_collector(store, queued)
    assert result['superseded'] and result['reason'] == 'storage-recovery-only'
    assert {job['id'] for job in store.list_jobs()} == before
    assert collectors.get(LEGACY_HOST) == legacy


@pytest.mark.parametrize('outcome', ('needs_attention', 'failed', 'cancelled', 'requeued', 'retried_success'))
def test_claimed_ambiguous_prior_native_job_refuses_staging_without_any_clearance_write(store, outcome):
    repo, zone, recovery, _ = setup_zone(store)
    queued = store.enqueue(LEGACY_HOST, monitoring_worker.KIND, {'zoneId': zone.id}, 'native-history')
    claimed = store.claim('fixture-prior-native')
    assert claimed['id'] == queued['id']
    if outcome in ('requeued', 'retried_success'):
        assert store.retry(claimed, 0, 'NATIVE_TRANSPORT_UNCERTAIN')
        if outcome == 'retried_success':
            attempt = store.claim('fixture-second-attempt')
            assert attempt['fence'] == 2 and store.finish(attempt, 'succeeded')
    else:
        assert store.finish(claimed, outcome, {'remoteMayBeRunning': True})
    before = store.get_job(queued['id'])
    with pytest.raises(DomainError, match=r'lack settled native outcomes: ' + queued['id']) as blocked:
        configure(repo, zone, recovery)
    assert LEGACY_HOST in str(blocked.value) and str(before['fence']) in str(blocked.value)
    assert store.get_job(queued['id']) == before
    assert repo.one(zone.id).revision == 1 and not recovery_staging.is_staged(store)
    assert len(repo.deployment_records(zone.id)) == 1


@pytest.fixture(params=('sqlite', 'postgresql'))
def race_store(request, store):
    if request.param == 'sqlite':
        yield store
        return
    url = os.environ.get('PLATFORM_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('Set PLATFORM_TEST_POSTGRES_URL for the native claim race')
    from platform_backend.modules.vps.schema import initialize

    schema = 'recovery_fixture_' + uuid4().hex
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.exec_driver_sql('CREATE SCHEMA ' + schema)
    fixture = copy(store)
    fixture.engine = engine.execution_options(schema_translate_map={None: schema})
    try:
        initialize(fixture.engine)
        with fixture.engine.begin() as connection:
            connection.execute(insert(hosts).values(**store.host('vps_one')))
        yield fixture
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql('DROP SCHEMA ' + schema + ' CASCADE')
        engine.dispose()


def test_worker_claim_precedes_staging_and_keeps_cas_unapplied(race_store):
    store = race_store
    repo, zone, recovery, _ = setup_zone(store)
    queued = store.enqueue('vps_one', observability_dns.KIND, {}, 'race-claimed')
    claimed = store.claim('fixture-in-progress')
    assert claimed['id'] == queued['id'] and claimed['status'] == 'running'
    assert not recovery_staging.is_staged(store, before_execution=True)
    with pytest.raises(DomainError, match='lack settled native outcomes'):
        configure(repo, zone, recovery)
    assert not recovery_staging.is_staged(store) and repo.one(zone.id).revision == 1


def test_staging_global_hold_requires_global_vps_authority(store):
    repo, zone, recovery, _ = setup_zone(store)
    service = ZoneService(repo, None, store.host, store.get_job, store.decrypt)
    manager = Principal(
        'zone-manager', False, (('platform', None, ('observability.zone.manage',)),),
        session_id='fixture-session',
    )
    with pytest.raises(DomainError, match='vps.command'):
        service.configure(manager, zone.id, recovery, 'available-site', 1, storage_recovery_only=True)
    assert repo.one(zone.id).revision == 1 and not recovery_staging.is_staged(store)
    assert service.configure(manager, zone.id, recovery, 'available-site', 1).revision == 2


def test_worker_claim_racing_an_uncommitted_stage_is_guarded(race_store, monkeypatch):
    store = race_store
    repo, zone, recovery, _ = setup_zone(store)
    queued = store.enqueue('vps_one', observability_dns.KIND, {}, 'race-stage-commits')
    staging, claiming = Event(), Event()
    original = recovery_staging.stage_storage_recovery

    def pause_after_marking(connection, zone_id):
        original(connection, zone_id)
        staging.set()
        assert claiming.wait(5)

    def worker():
        assert staging.wait(5)
        if store.engine.dialect.name == 'sqlite':
            # SQLite serializes the claim with the writer transaction.
            claiming.set()
        claimed = store.claim('fixture-racing')
        assert claimed['id'] == queued['id']
        # PostgreSQL can commit the claim before the stage commits. The worker
        # must still cross the placement gate after the staging writer.
        claiming.set()
        return observability_dns.publish_observability_dns(store, claimed)

    monkeypatch.setattr(recovery_staging, 'stage_storage_recovery', pause_after_marking)
    monkeypatch.setattr(store, 'network', lambda *args: pytest.fail('Racing job reached mesh network'))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker)
        configure(repo, zone, recovery)
        assert future.result(timeout=5) == {'superseded': True, 'reason': 'storage-recovery-only'}


@pytest.mark.parametrize('configure_first', (True, False))
def test_postgres_stage_and_retry_cannot_overwrite_a_claimed_generation(race_store, monkeypatch, configure_first):
    store = race_store
    if store.engine.dialect.name != 'postgresql':
        pytest.skip('Verify the PostgreSQL deployment row lock')
    repo, zone, recovery, _ = setup_zone(store)
    locked, racing = Event(), Event()
    original = repo._enqueue

    def enqueue(connection, deployment_id, host_id, zone_id, site, generation, **kwargs):
        if current_thread().name.startswith('first-recovery'):
            locked.set()
            assert racing.wait(7)
        return original(connection, deployment_id, host_id, zone_id, site, generation, **kwargs)

    def signal_row_lock(connection, cursor, statement, params, context, executemany):
        if (current_thread().name.startswith('second-recovery')
                and 'observability_deployments' in statement and 'FOR UPDATE' in statement):
            racing.set()

    def retry():
        return repo.retry(zone.id, 'primary', expected_generation=1, advance_beyond_fence=1000001)

    monkeypatch.setattr(repo, '_enqueue', enqueue)
    event.listen(store.engine, 'before_cursor_execute', signal_row_lock)
    try:
        with (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix='first-recovery') as first,
            ThreadPoolExecutor(max_workers=1, thread_name_prefix='second-recovery') as second,
        ):
            stage = lambda: configure(repo, zone, recovery)
            winner = first.submit(stage if configure_first else retry)
            assert locked.wait(7)
            loser = second.submit(retry if configure_first else stage)
            winner.result(timeout=8)
            with pytest.raises(DomainError, match='generation changed' if configure_first else 'in progress'):
                loser.result(timeout=8)
    finally:
        event.remove(store.engine, 'before_cursor_execute', signal_row_lock)
    primary = next(row for row in repo.deployment_records(zone.id) if row['site'] == 'primary')
    assert primary['generation'] == 2
    assert recovery_staging.is_staged(store, zone.id) is configure_first
