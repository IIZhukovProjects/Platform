from .support import store, AGENT_TOKEN
import json
import time
from concurrent.futures import ThreadPoolExecutor
import pytest
from sqlalchemy import update
from platform_backend.modules.vps.repository import hosts, jobs

def test_enqueue_idempotency_and_payload_conflict(store):
    one = store.enqueue('vps_one', 'vps.command', {'argv': ['true']}, 'key')
    assert store.enqueue('vps_one', 'vps.command', {'argv': ['true']}, 'key')['id'] == one['id']
    with pytest.raises(ValueError):
        store.enqueue('vps_one', 'vps.command', {'argv': ['false']}, 'key')

def test_concurrent_claim_is_exclusive(store):
    store.enqueue('vps_one', 'vps.observe', {}, 'one')
    store.enqueue('vps_one', 'vps.observe', {}, 'two')
    with ThreadPoolExecutor(max_workers=8) as pool:
        claimed = list(pool.map(lambda i: store.claim('worker-' + str(i)), range(8)))
    assert sum((value is not None for value in claimed)) == 1

def test_lease_fencing_rejects_old_owner(store):
    store.enqueue('vps_one', 'vps.observe', {}, 'one')
    old = store.claim('old')
    with store.engine.begin() as c:
        c.execute(update(jobs).where(jobs.c.id == old['id']).values(lease_until=time.time() - 1))
    assert not store.heartbeat(old)
    assert not store.finish(old, 'succeeded', {'fake': True})
    new = store.claim('new')
    assert new['fence'] == old['fence'] + 1
    assert not store.finish(old, 'succeeded', {'fake': True})
    assert store.finish(new, 'succeeded', {'real': True})
    assert json.loads(store.get_job(old['id'])['result']) == {'real': True}

def test_durable_schedule_is_deduplicated(store):
    store.schedule_observations(now=100)
    store.schedule_observations(now=100)
    store.schedule_observations(now=130)
    assert len(store.list_jobs()) == 1
    job = store.claim('worker')
    store.finish(job, 'succeeded')
    store.schedule_observations(now=130)
    assert len(store.list_jobs()) == 2
    store.schedule_observations(now=130)
    assert len(store.list_jobs()) == 2

def test_persistence_reopen_and_no_plaintext_credentials(store):
    identity = store.enqueue('vps_one', 'vps.observe', {}, 'persist')['id']
    with store.engine.connect() as c:
        raw = c.execute(hosts.select()).mappings().one()
        assert 'private-password' not in raw['credential'] and AGENT_TOKEN not in raw['credential']
    store.engine.dispose()
    assert store.get_job(identity)['status'] == 'queued'
    assert store.decrypt(store.host('vps_one')['credential'])['password'] == 'private-password'
