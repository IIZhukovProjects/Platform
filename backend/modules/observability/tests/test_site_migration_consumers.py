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
