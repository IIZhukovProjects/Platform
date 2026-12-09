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

def test_probe_schedule_is_exclusive_and_recovers_expired_lease(store, monkeypatch):
    clock = [100]
    monkeypatch.setattr(store, 'lease_time', lambda connection: clock[0])
    with ThreadPoolExecutor(max_workers=4) as pool:
        claimed = list(pool.map(lambda _: store.claim_probe(), range(4)))
    first, = [probe for probe in claimed if probe is not None]
    assert first['host']['id'] == 'vps_one'
    clock[0] += 61
    retry = store.claim_probe()
    assert retry['token'] != first['token']
    assert not store.finish_probe(first, error='Expired')
    assert store.finish_probe(retry, error='ConnectError')
    assert store.claim_probe() is None
    from platform_backend.modules.vps.probes import INTERVAL
    clock[0] += INTERVAL
    assert store.claim_probe()
    assert store.list_jobs() == []

def test_persistence_reopen_and_no_plaintext_credentials(store):
    identity = store.enqueue('vps_one', 'vps.observe', {}, 'persist')['id']
    with store.engine.connect() as c:
        raw = c.execute(hosts.select()).mappings().one()
        assert 'private-password' not in raw['credential'] and AGENT_TOKEN not in raw['credential']
    store.engine.dispose()
    assert store.get_job(identity)['status'] == 'queued'
    assert store.decrypt(store.host('vps_one')['credential'])['password'] == 'private-password'
def test_operations_order_index_is_added_to_existing_databases(store):
    from sqlalchemy import delete, inspect
    from platform_backend.modules.vps.repository import jobs_created_index
    from platform_backend.modules.vps.schema import initialize, versions

    with store.engine.begin() as connection:
        jobs_created_index.drop(connection)
        connection.execute(delete(versions).where(versions.c.version == 40))
    initialize(store.engine)
    initialize(store.engine)
    indexes = inspect(store.engine).get_indexes('control_jobs')
    assert next(i for i in indexes if i['name'] == 'ix_control_jobs_created')['column_names'] == ['created_at', 'id']
