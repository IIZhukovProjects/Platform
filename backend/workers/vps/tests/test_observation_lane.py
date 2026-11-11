from platform_backend.api.tests.support import store
from platform_vps_worker import worker

def test_observations_continue_while_control_job_owns_lease(store):
    command = store.enqueue('vps_one', 'vps.command', {'argv': ['sleep', '30']}, 'long')
    active = store.claim('control', lane='control')
    assert active['id'] == command['id']
    observed = store.enqueue('vps_one', 'vps.observe', {}, 'fresh')
    observer = store.claim('metrics', lane='observe')
    assert observer['id'] == observed['id']
    assert store.claim('another-control', lane='control') is None
    store.enqueue('vps_one', 'vps.observe', {}, 'next')
    assert store.claim('other-metrics', lane='observe') is None
    assert store.finish(observer, 'succeeded')
    assert store.claim('other-metrics', lane='observe') is not None

def test_late_observation_cannot_resurrect_detached_host(store, monkeypatch):

    class Client:

        def __init__(self, *args):
            pass

        def close(self):
            pass

        def request(self, *args, **kwargs):
            store.save_host('vps_one', status='detached')
            return {'agent': {'identity': 'remote', 'version': '0.2.0', 'configGeneration': 0}, 'cpu': {'cores': 1}}
    monkeypatch.setattr(worker, 'AgentClient', Client)
    operation = store.enqueue('vps_one', 'vps.observe', {}, 'late')
    worker.once(store, 'observer', lane='observe')
    assert store.get_job(operation['id'])['status'] == 'succeeded'
    assert store.host('vps_one')['status'] == 'detached' and store.host('vps_one')['observation'] == '{}'
