import json
from sqlalchemy import select
from types import SimpleNamespace
from dataclasses import replace
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.observability.monitoring_repository import monitoring
from platform_backend.modules.observability.monitoring_migration import MonitoringMigrationProvider, MonitoringTransferRuntime
from .test_storage_recovery import setup_zone, LEGACY_HOST


def test_central_evaluator_success_preserves_credential_and_pause(store, monkeypatch):
    _, zone, _, monitor = setup_zone(store)
    from platform_backend.modules.observability.repository import ZoneRepository
    ZoneRepository(store).signing_key(zone.id)
    store.config = replace(store.config, observability_reconcile_vps_ids=None)
    expected = monitor.get(zone.id)
    item = {'id': 'monitor', 'payload': {'zone': zone.model_dump(mode='json'), 'configuration': expected.model_dump(mode='json'), 'sourceProofs': {'imageProof': {'services': {name: 'sha256:' + 'b' * 64 for name in ('prometheus', 'alertmanager', 'blackbox')}, 'imageBytes': 100, 'archiveMaxBytes': 1000}}}}
    parent = {'id': 'parent', 'sourceVpsId': LEGACY_HOST, 'targetVpsId': 'vps_new'}
    from sqlalchemy import insert
    from platform_backend.modules.vps.repository import hosts
    with store.engine.begin() as c:
        c.execute(insert(hosts).values({**store.host(LEGACY_HOST), 'id': 'vps_new', 'name': 'Target', 'mesh_ip': '10.77.0.10'}))
        credential = c.scalar(select(monitoring.c.credential).where(monitoring.c.zone_id == zone.id))
    from platform_backend.modules.observability.site_migration_native import NativeSiteTransfer
    calls = []
    def task(self, node, action, payload, transfer, generation):
        calls.append((node.vpsId, action))
        if action == 'stage-observability-site':
            bundle = json.loads(payload['files']['compose.json'])
            assert 'alertmanager' in bundle['services']
            return {'staged': True}
        if action == 'export-observability-images':
            return {'snapshotId': payload['snapshotId'], 'size': 7, 'sha256': 'a' * 64}
        if action == 'import-observability-images':
            return {'loaded': True, 'images': payload['expectedImages']}
        if action == 'snapshot-observability-site':
            return {'snapshotId': payload['snapshotId'], 'size': 7, 'sha256': 'a' * 64, 'sourceInstanceId': node.instanceId, 'sourceContainers': [{'id': 'c' * 64, 'image': 'sha256:' + 'd' * 64}]}
        if action == 'retire-observability-source':
            assert payload['containers'] == [{'id': 'c' * 64, 'image': 'sha256:' + 'd' * 64}]
            return {'retired': True}
        if action == 'restore-observability-site':
            return {'restored': True, 'sha256': 'a' * 64}
        if action == 'probe-observability-site':
            return {'ready': True, 'ingestionStarted': False, 'configurationValidated': True}
        if action == 'inspect':
            return {'services': [{'service': service, 'state': 'running'} for service in ('prometheus', 'alertmanager', 'blackbox')]}
        return {'changed': True}
    monkeypatch.setattr(MonitoringTransferRuntime, 'capacity', lambda *args: None)
    monkeypatch.setattr(NativeSiteTransfer, 'task', task)
    monkeypatch.setattr(NativeSiteTransfer, 'relay', lambda *args: {'size': 7, 'sha256': 'a' * 64})
    provider = MonitoringMigrationProvider(store, lambda *args: None)
    actor, step = SimpleNamespace(require=lambda *args: None), {}
    for _ in range(25):
        if provider.advance(actor, item, parent, step):
            break
    assert step['transferPhase'] == 'complete'
    current = monitor.get(zone.id)
    assert current.vpsId == 'vps_new' and current.telegramEnabled is False
    assert current.telegramRevision == expected.telegramRevision
    with store.engine.connect() as c:
        assert c.scalar(select(monitoring.c.credential).where(monitoring.c.zone_id == zone.id)) == credential
    assert (LEGACY_HOST, 'stop') in calls
    assert not any(host == LEGACY_HOST and action in ('start', 'apply') for host, action in calls)


def test_evaluator_accepts_only_exact_prior_platform_reference_cas(store):
    from sqlalchemy import update
    from platform_backend.common.errors import DomainError
    import pytest
    _, zone, _, monitor = setup_zone(store)
    expected = monitor.get(zone.id).model_copy(update={'platformApiVpsIds': [LEGACY_HOST]})
    transformed = expected.model_copy(update={'platformApiVpsIds': ['vps_new'], 'generation': expected.generation + 1, 'hostCollectorGeneration': None})
    with store.engine.begin() as c:
        c.execute(update(monitoring).where(monitoring.c.zone_id == zone.id).values(payload=transformed.model_dump_json()))
    runtime = MonitoringTransferRuntime(store, lambda *args: None, expected.model_dump(mode='json'))
    parent = {'id': 'parent', 'sourceVpsId': LEGACY_HOST, 'targetVpsId': 'vps_new'}
    runtime.authority(parent, zone.model_dump(mode='json'), {})
    assert runtime.expected == transformed
    assert runtime.adopted_config(parent).platformApiVpsIds == ['vps_new']
    with store.engine.begin() as c:
        c.execute(update(monitoring).where(monitoring.c.zone_id == zone.id).values(payload=transformed.model_copy(update={'telegramEnabled': True}).model_dump_json()))
    with pytest.raises(DomainError):
        runtime.authority(parent, zone.model_dump(mode='json'), {})


def test_recovery_evaluator_keeps_primary_owner_and_distinct_native_identity(store):
    _, zone, recovery, monitor = setup_zone(store)
    expected = monitor.get(zone.id)
    runtime = MonitoringTransferRuntime(store, lambda *args: None, expected.model_dump(mode='json'), 'recovery')
    parent = {'id': 'parent', 'sourceVpsId': recovery.vpsId, 'targetVpsId': 'vps_new'}
    assert runtime.node(zone.model_dump(mode='json'), recovery.vpsId).instanceId == 'obs-mon-' + zone.id + '-recovery'
    assert runtime.adopted_config(parent).vpsId == expected.vpsId
    assert runtime.adopted_config(parent).generation == expected.generation + 1
    assert runtime.adopted_config(parent).telegramEnabled is False
