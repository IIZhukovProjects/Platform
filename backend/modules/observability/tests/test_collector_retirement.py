import json
from types import SimpleNamespace
import pytest
from sqlalchemy import insert
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.observability.collector_retirement import _CollectorRetirementExecution, host_retiring
from platform_backend.modules.observability.repository import CollectorRepository, collectors
from .test_storage_recovery import setup_zone, LEGACY_HOST


def setup_retirement(store, monkeypatch):
    _, zone, _, _ = setup_zone(store)
    with store.engine.begin() as c:
        c.execute(insert(collectors).values(host_id=LEGACY_HOST, zone_id=zone.id, generation=1, enabled=1, job_id=None))
    monkeypatch.setattr('platform_backend.modules.observability.collector_retirement.check_capacity', lambda *args: None)
    provider = _CollectorRetirementExecution(store, lambda *args: None)
    calls = []
    def task(node, action, payload, *args):
        calls.append(action)
        if action == 'retire-observability-collector':
            return {'drained': True, 'stopped': True, 'otelQueueEmpty': True, 'alloyWalEmpty': True, 'proof': 'stopped-empty-v1'}
        if action == 'retire-observability-source':
            return {'retired': True}
        return {'snapshotId': payload['snapshotId'], 'size': 7, 'sha256': 'a' * 64, 'sourceInstanceId': node.instanceId, 'sourceContainers': [{'id': 'c' * 64, 'image': 'sha256:' + 'd' * 64}]}
    provider.native.task = task
    provider.native.relay = lambda *args: {'size': 7, 'sha256': 'a' * 64}
    item = {'id': 'collector', 'payload': {'consumer': {'kind': 'observability-collector'}, 'zoneId': zone.id,
        'reservation': {'cpu': .25, 'memory': 64 * 1024**2, 'disk': 1024**3, 'dataBytes': 0}}}
    parent = {'id': 'parent', 'sourceVpsId': LEGACY_HOST, 'targetVpsId': 'vps_two'}
    return provider, item, parent, calls


def test_idle_retirement_retains_archive_and_does_not_restart_source_or_target_identity(store, monkeypatch):
    provider, item, parent, calls = setup_retirement(store, monkeypatch)
    actor, step = SimpleNamespace(require=lambda *args: None), {}
    for _ in range(5):
        if provider.advance(actor, item, parent, step):
            break
    assert step['retirementPhase'] == 'complete'
    assert step['sourceArchiveRetained'] and step['targetArchiveRetained']
    assert calls == ['retire-observability-collector', 'snapshot-observability-site', 'retire-observability-source']
    assert CollectorRepository(store).get(LEGACY_HOST) is None
    assert host_retiring(store, LEGACY_HOST)
    assert CollectorRepository(store).ensure_enabled(item['payload']['zoneId'], LEGACY_HOST) is None
    assert provider.advance(actor, item, parent, step)


def test_archive_corruption_cannot_remove_source_catalog(store, monkeypatch):
    provider, item, parent, _ = setup_retirement(store, monkeypatch)
    actor, step = SimpleNamespace(require=lambda *args: None), {}
    provider.advance(actor, item, parent, step)
    provider.advance(actor, item, parent, step)
    provider.native.relay = lambda *args: {'size': 7, 'sha256': 'b' * 64}
    with pytest.raises(DomainError):
        provider.advance(actor, item, parent, step)
    assert step['retirementPhase'] == 'relay'
    assert CollectorRepository(store).get(LEGACY_HOST)['enabled'] == 1
    assert host_retiring(store, LEGACY_HOST)


def test_populated_replay_archives_before_start_and_waits_for_native_drain(store, monkeypatch):
    provider, item, parent, _ = setup_retirement(store, monkeypatch)
    item['payload']['replay'] = True
    item['payload']['sourceProofs'] = {'imageProof': {'services': {'metrics': 'sha256:' + 'b' * 64}}}
    calls, ready = [], [False]
    def task(node, action, payload, *args):
        calls.append(action)
        if action == 'prepare-observability-retirement':
            return {'prepared': True, 'snapshot': {'snapshotId': payload['snapshotId'], 'size': 7, 'sha256': 'a' * 64}}
        if action == 'start-observability-retirement':
            assert 'archive-retained' in calls
            return {'replaying': True}
        if action == 'retire-observability-source':
            assert payload['containers'] == [{'id': 'e' * 64, 'image': 'sha256:' + 'd' * 64}]
            return {'retired': True}
        return {'sourceInstanceId': node.instanceId, 'sourceContainers': [{'id': 'e' * 64, 'image': 'sha256:' + 'd' * 64}], 'drained': ready[0], 'stopped': ready[0], 'otelQueueEmpty': True, 'alloyWalEmpty': True, 'proof': 'pinned-replay-v1'}
    provider.native.task = task
    def relay(*args):
        calls.append('archive-retained')
        return {'size': 7, 'sha256': 'a' * 64}
    provider.native.relay = relay
    actor, step = SimpleNamespace(require=lambda *args: None), {}
    for _ in range(4):
        assert not provider.advance(actor, item, parent, step)
    assert step['retirementPhase'] == 'prove-replay'
    assert CollectorRepository(store).get(LEGACY_HOST)['enabled'] == 1
    ready[0] = True
    assert not provider.advance(actor, item, parent, step)
    assert not provider.advance(actor, item, parent, step)
    assert CollectorRepository(store).get(LEGACY_HOST)['enabled'] == 1
    assert provider.advance(actor, item, parent, step)
    assert step['sourceContainersRetired']
    assert step['drainProof'] == 'pinned-replay-v1'
    assert CollectorRepository(store).get(LEGACY_HOST) is None
