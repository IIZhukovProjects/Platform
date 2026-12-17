"""A scoped telemetry rollout cannot reach foreign hosts through old jobs."""

import importlib
import json
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest
from platform_backend.settings import Settings
from platform_backend.modules.observability.service import allows_host
from platform_backend.modules.vps.tests.support import store as store


def test_typed_reconcile_scope_preserves_legacy_and_can_explicitly_disable_all_hosts():
    first, second = 'vps_' + '1' * 32, 'vps_' + '2' * 32
    assert Settings.load({}).observability_reconcile_vps_ids is None
    assert Settings.load({'PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS': ''}).observability_reconcile_vps_ids == frozenset()
    scoped = Settings.load({'PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS': first + ', ' + second})
    assert scoped.observability_reconcile_vps_ids == frozenset((first, second))
    with pytest.raises(ValueError, match='RECONCILE_VPS_IDS'):
        Settings.load({'PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS': '188.130.139.188'})
    assert allows_host(SimpleNamespace(config=Settings()), 'legacy')
    assert not allows_host(SimpleNamespace(config=replace(Settings(), observability_reconcile_vps_ids=frozenset())), 'legacy')


def test_empty_scope_foundation_skips_inventory_and_backup_bookkeeping_before_database():
    from platform_backend.modules.observability.service import reconcile_disabled
    from platform_backend.modules.observability.backup_schedule import BackupSchedules
    from platform_vps_worker.monitoring import schedule_monitoring
    from platform_vps_worker.observability_dns import schedule_dns
    value = SimpleNamespace(config=SimpleNamespace(observability_reconcile_vps_ids=frozenset()))
    # No engine, repositories, network/catalog lookup or enqueue is available.
    schedule_monitoring(value)
    schedule_dns(value)
    BackupSchedules(SimpleNamespace(store=value)).tick()
    assert reconcile_disabled(value)
    assert not reconcile_disabled(SimpleNamespace(config=Settings()))
    assert not reconcile_disabled(SimpleNamespace(config=replace(Settings(), observability_reconcile_vps_ids=frozenset({'one'}))))


@pytest.mark.parametrize('module,function,kwargs', [
    ('observability', 'deploy_zone_site', {}),
    ('observability_host', 'configure_host_collector', {}),
    ('monitoring', 'apply_monitoring', {}),
    ('monitoring', 'apply_monitoring', {'host': True}),
    ('notifications', 'set_telegram_delivery', {'client_factory': None}),
    ('observability_backups', 'run_journal_job', {}),
    ('observability_backups', 'prune_journal_backup', {}),
    ('observability_dns', 'publish_observability_dns', {}),
])
def test_preexisting_foreign_jobs_are_superseded_before_db_payload_or_any_rpc(module, function, kwargs):
    worker = importlib.import_module('platform_vps_worker.' + module)
    # No engine, host lookup, network method or client is available. Even
    # malformed old payloads must be stopped before entering a foreign handler.
    value = SimpleNamespace(config=SimpleNamespace(observability_reconcile_vps_ids=frozenset({'allowed'})))
    result = getattr(worker, function)(value, {'host_id': 'foreign', 'input': 'not-json'}, **kwargs)
    assert result == {'superseded': True, 'reason': 'observability-reconcile-scope', 'hostId': 'foreign'}


def test_monitoring_scheduler_filters_host_central_and_handoff_jobs(monkeypatch):
    from platform_vps_worker import monitoring as worker
    catalog = {'hosts': [{'id': 'allowed'}, {'id': 'foreign'}],
               'centralSites': [{'vpsId': 'allowed'}, {'vpsId': 'foreign'}]}
    config = SimpleNamespace(zoneId='zone', generation=1, vpsId='allowed', catalogDigest=worker.catalog_digest(catalog))
    handoffs, jobs = [], []
    monkeypatch.setattr(worker, 'ZoneRepository', lambda _: SimpleNamespace(
        list=lambda: [SimpleNamespace(id='zone')], fanout_endpoints=lambda _: ['a', 'b']))
    monkeypatch.setattr(worker, 'CollectorRepository', lambda _: SimpleNamespace(
        list=lambda _: [{'host_id': 'allowed'}, {'host_id': 'foreign'}],
        prepare_fanout=lambda row: handoffs.append(row['host_id'])))
    monkeypatch.setattr(worker, 'MonitoringRepository', lambda _: SimpleNamespace(
        list=lambda: [config], catalog=lambda _: catalog))
    monkeypatch.setattr(worker, 'is_staged', lambda *args: False)
    value = SimpleNamespace(config=SimpleNamespace(observability_reconcile_vps_ids=frozenset({'allowed'})),
        has_pending_job=lambda *args: False, enqueue=lambda *args: jobs.append(args))
    monkeypatch.setattr('platform_backend.modules.observability.collector_retirement.host_retiring', lambda *args: False)
    worker.schedule_monitoring(value)
    assert handoffs == ['allowed']
    assert [(job[0], job[1]) for job in jobs] == [
        ('allowed', worker.HOST_KIND), ('allowed', worker.KIND)]


def test_collector_repository_handoff_does_not_open_database_for_foreign_host():
    from platform_backend.modules.observability.repository import CollectorRepository
    value = SimpleNamespace(config=SimpleNamespace(observability_reconcile_vps_ids=frozenset({'allowed'})))
    repository = CollectorRepository(value)
    assert repository.prepare_fanout({'host_id': 'foreign'}) is None
    assert repository.relay_handoff('foreign', None) is None


@pytest.mark.parametrize('kind', ['observability.journal-backup', 'observability.journal-restore'])
def test_backup_secondary_endpoint_scope_is_checked_before_even_capability_rpc(store, monkeypatch, kind):
    from platform_vps_worker import observability_backups as worker
    from platform_backend.modules.observability.tests.test_available_site import ha_zone, complete_jobs
    repository, zone, _ = ha_zone(store)
    complete_jobs(store)
    store.config = replace(store.config, observability_reconcile_vps_ids=frozenset({'vps_one'}))
    monkeypatch.setattr(worker, 'AgentTasks', lambda _: pytest.fail('A foreign artifact endpoint must stop all RPCs'))
    request = {'zoneId': zone.id, 'site': 'primary', 'target': {'vpsId': 'vps_two'}, 'backupId': 'qa-backup'}
    monkeypatch.setattr(worker.JournalBackups, 'backup_job', lambda *args: {
        'status': 'succeeded', 'result': json.dumps({'targetVpsId': 'vps_two'})})
    result = worker.run_journal_job(store, {'id': 'qa-job', 'host_id': 'vps_one', 'kind': kind,
        'fence': 1, 'input': json.dumps(request)})
    assert result['superseded'] and result['hostId'] == 'vps_two'


def test_foreign_dns_hub_is_not_scheduled_or_contacted(monkeypatch):
    from platform_vps_worker import observability_dns
    monkeypatch.setattr(observability_dns, 'is_staged', lambda _: False)
    value = SimpleNamespace(config=SimpleNamespace(observability_reconcile_vps_ids=frozenset({'allowed'})),
        network=lambda: {'hub_host': {'id': 'foreign'}, 'host_specs': {'foreign': {}}})
    observability_dns.schedule_dns(value)  # No host lookup or enqueue is available after scope rejection.


@pytest.mark.parametrize('host_id,renews', [('foreign', False), ('allowed', True)])
def test_observation_keeps_foreign_health_read_without_trace_config_or_credentials(host_id, renews, store):
    from platform_vps_worker.jobs import read_observation
    @dataclass
    class Target:
        endpoint: str
    calls, targets = [], []
    class Client:
        def request(self, method, path, *args):
            calls.append((method, path))
            return {'traceExpiresAt': 0, 'observedAt': 'qa'}
        def close(self):
            calls.append(('close', ''))
    value = SimpleNamespace(config=SimpleNamespace(observability_reconcile_vps_ids=frozenset({'allowed'})),
        decrypt=lambda _: {'agent_token': 'qa-only'})
    if renews:
        value.engine = store.engine
    host = {'id': host_id, 'public': json.dumps({'agentUrl': 'http://qa-agent'}), 'credential': 'qa-only'}
    def trace_targets():
        targets.append(True)
        return [Target('http://qa-gateway')]
    assert read_observation(value, host, lambda *args: Client(), trace_targets) == {'observedAt': 'qa', 'distribution': None}
    assert calls == ([('GET', '/v1/system/observation'), ('PUT', '/v1/telemetry/traces'), ('close', '')]
                     if renews else [('GET', '/v1/system/observation'), ('close', '')])
    assert bool(targets) == renews
