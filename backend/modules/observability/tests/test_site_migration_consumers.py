from types import SimpleNamespace
import pytest
from sqlalchemy import insert, select
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.observability.repository import collectors
from platform_backend.modules.observability import site_migration_consumers as consumers
from .test_storage_recovery import setup_zone, succeeded


def test_known_consumer_refresh_is_stable_and_waits_for_outcome(store, monkeypatch):
    _, zone, _, _ = setup_zone(store)
    job = store.enqueue('vps_two', 'observability.collector', {'zoneId': zone.id}, 'original-consumer')
    succeeded(store, job['id'], enabled=True)
    with store.engine.begin() as c:
        c.execute(insert(collectors).values(host_id='vps_two', zone_id=zone.id, generation=4, enabled=1, job_id=job['id']))
    runtime = SimpleNamespace(store=store, parent_authority=lambda *args: None)
    monkeypatch.setattr(consumers, 'reservation', lambda *args: {'currentFence': 0, 'imageProof': {'services': {'host-collector': 'sha256:' + 'b' * 64}, 'imageBytes': 100, 'archiveMaxBytes': 1000}})
    proofs = consumers.plan(runtime, zone.model_dump(mode='json'), 'vps_one', 'vps_legacy')
    assert len(proofs) == 1 and proofs[0]['jobId'] == job['id']
    parent = {'id': 'parent', 'sourceVpsId': 'vps_one', 'targetVpsId': 'vps_legacy'}
    step = {}
    assert consumers.refresh(runtime, zone.model_dump(mode='json'), parent, step, 'transfer', proofs) is False
    identity = next(iter(step['consumerRefresh'].values()))
    assert consumers.refresh(runtime, zone.model_dump(mode='json'), parent, {}, 'transfer', proofs) is False
    with store.engine.connect() as c:
        assert c.scalar(select(collectors.c.generation).where(collectors.c.host_id == 'vps_two')) == 5
    succeeded(store, identity, enabled=True)
    assert consumers.refresh(runtime, zone.model_dump(mode='json'), parent, step, 'transfer', proofs)


def test_superseded_consumer_cannot_certify_distribution(store):
    setup_zone(store)
    job = store.enqueue('vps_two', 'observability.monitoring-host', {}, 'superseded-consumer')
    succeeded(store, job['id'], superseded=True)
    with pytest.raises(DomainError, match='superseded'):
        consumers.complete(store, [job['id']])


def test_target_consolidation_keeps_catalog_until_exact_stopped_containers_removed(store):
    from platform_backend.modules.observability.site_migration_collectors import SiteCollectors
    from platform_backend.modules.observability.repository import CollectorRepository
    _, zone, _, _ = setup_zone(store)
    with store.engine.begin() as c:
        c.execute(insert(collectors).values(host_id='vps_two', zone_id=zone.id, generation=4, enabled=1, job_id=None))
    record = CollectorRepository(store).get('vps_two')
    containers = [{'id': 'e' * 64, 'image': 'sha256:' + 'd' * 64}]
    ready = [False]
    def task(node, action, payload, *args):
        if action == 'prove-observability-retirement':
            return {'drained': True, 'stopped': True, 'otelQueueEmpty': True, 'alloyWalEmpty': True, 'sourceInstanceId': 'original-target-collector', 'sourceContainers': containers}
        assert action == 'retire-observability-source' and payload == {'containers': containers}
        return {'retired': True} if ready[0] else None
    runtime = SimpleNamespace(store=store, parent_authority=lambda *args: None, transport=SimpleNamespace(task=task))
    provider = SiteCollectors(runtime)
    baseline = {**record, 'instanceId': 'original-target-collector', 'archiveDiskBudget': 100, 'imageProof': {}}
    parent = {'id': 'parent', 'sourceVpsId': 'vps_one', 'targetVpsId': 'vps_two'}
    step = {'targetCollector': {'phase': 'prove'}}
    assert not provider.target(zone.model_dump(mode='json'), parent, step, 'transfer', baseline)
    assert not provider.target(zone.model_dump(mode='json'), parent, step, 'transfer', baseline)
    assert CollectorRepository(store).get('vps_two') is not None
    ready[0] = True
    assert not provider.target(zone.model_dump(mode='json'), parent, step, 'transfer', baseline)
    assert CollectorRepository(store).get('vps_two') is not None
    assert provider.target(zone.model_dump(mode='json'), parent, step, 'transfer', baseline)
    assert CollectorRepository(store).get('vps_two') is None
