import time
from sqlalchemy import update
from platform_backend.modules.vps.tests.support import store
from platform_backend.modules.vps.repository import jobs

def test_retry_backoff_is_durable_and_not_claimed_early(store):
    first = store.enqueue('vps_one', 'agent.upgrade', {'version': '0.2.0'}, 'upgrade')
    owner = store.claim('one')
    assert store.retry(owner, 30, 'AuthenticationException')
    assert store.get_job(first['id'])['status'] == 'queued'
    assert store.claim('two') is None
    with store.engine.begin() as connection:
        connection.execute(update(jobs).where(jobs.c.id == first['id']).values(lease_until=time.time() - 1))
    resumed = store.claim('two')
    assert resumed['id'] == first['id'] and resumed['fence'] > owner['fence']
    assert store.finish(resumed, 'succeeded')
    assert not store.retry(owner, 30, 'old')
