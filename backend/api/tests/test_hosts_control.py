import json
import time
import pytest
from sqlalchemy import select, update
from platform_backend.api.tests.support import store, api
from platform_vps_worker import worker
from platform_backend.modules.vps.repository import settings

@pytest.fixture
def inventory(monkeypatch):
    events = []
    projects = [{'projectId': 'demo', 'digest': 'digest-one', 'containers': [{'Name': 'demo-app'}]}]

    class Client:

        def __init__(self, *args):
            pass

        def request(self, method, path, data=None):
            events.append((method, path, data))
            if path == '/v1/projects':
                return {'projects': projects}
            if path == '/v1/lifecycle/detach':
                return {'revoked': True, 'status': 'scheduled'}
            if path.endswith('/down'):
                return {'status': 'succeeded'}
            if path.endswith('/cancel'):
                return {'status': 'cancelled'}
            raise AssertionError(path)

        def close(self):
            pass
    monkeypatch.setattr('platform_backend.infrastructure.vps.client.AgentClient', Client)

    def uninstall(*args):
        events.append(('uninstall', args, None))
        return {'agentStopped': True, 'agentCredentialRevoked': True, 'networkRetained': True}
    monkeypatch.setattr('platform_vps_worker.bootstrap.uninstall_agent', uninstall)
    return (projects, events)

def test_real_metadata_revision_filter_and_maintenance(api, store):
    changed = api.patch('/api/v1/vps/vps_one', json={'maintenance': True, 'labels': {'role': 'apps'}, 'schedulingEnabled': False}, headers={'If-Match': '"1"'})
    assert changed.status_code == 200, changed.text
    value = changed.json()['entities']['vps']['vps_one']
    assert value['maintenance'] and value['revision'] == 2 and (value['labels'] == {'role': 'apps'})
    assert not value['schedulingEnabled']
    assert api.patch('/api/v1/vps/vps_one', json={'maintenance': False}, headers={'If-Match': '"1"'}).status_code == 412
    assert api.get('/api/v1/vps?maintenance=false').json()['data'] == []
    assert len(api.get('/api/v1/vps?maintenance=true&q=one').json()['data']) == 1
    assert api.patch('/api/v1/vps/vps_one', json={'name': 'new-name'}, headers={'If-Match': '"2"'}).status_code == 200

def test_detach_plan_is_persisted_authenticated_and_scoped(api, store, inventory):
    response = api.post('/api/v1/vps/vps_one/detach-plans', json={})
    assert response.status_code == 200, response.text
    plan = response.json()
    assert plan['instanceIds'] == ['demo'] and plan['networkRetained']
    with store.engine.connect() as c:
        encrypted = c.execute(select(settings.c.value).where(settings.c.key == 'detach:' + plan['planId'])).scalar_one()
    assert 'digest-one' not in encrypted
    assert store.decrypt(encrypted)['vpsId'] == 'vps_one'
    bad = api.post('/api/v1/vps/vps_one/detach', json={'planId': plan['planId'], 'confirmName': 'wrong', 'instanceDisposition': 'retain'}, headers={'Idempotency-Key': 'bad'})
    assert bad.status_code == 409

@pytest.mark.parametrize('disposition', ['retain', 'stop-owned'])
def test_detach_real_workflow_preserves_network(api, store, inventory, disposition):
    projects, events = inventory
    plan = api.post('/api/v1/vps/vps_one/detach-plans', json={}).json()
    body = {'planId': plan['planId'], 'confirmName': 'one', 'instanceDisposition': disposition}
    response = api.post('/api/v1/vps/vps_one/detach', json=body, headers={'Idempotency-Key': 'detach'})
    assert response.status_code == 202, response.text
    operation = response.json()['data']['id']
    assert worker.once(store, 'worker')
    assert store.get_job(operation)['status'] == 'succeeded'
    assert store.host('vps_one')['status'] == 'detached'
    assert any((e[1] == '/v1/lifecycle/detach' for e in events))
    assert not any((e[0] == 'uninstall' for e in events))
    assert any((e[1].endswith('/down') for e in events if isinstance(e[1], str))) == (disposition == 'stop-owned')
    assert api.post('/api/v1/vps/vps_one/detach', json=body, headers={'Idempotency-Key': 'detach'}).json()['data']['id'] == operation
    assert api.post('/api/v1/vps/vps_one/commands', json={'argv': ['true']}, headers={'Idempotency-Key': 'after'}).status_code == 409
    host = api.get('/api/v1/vps/vps_one').json()['entities']['vps']['vps_one']
    assert not host['schedulingEnabled'] and host['preparationState'] == 'unprepared'

def test_changed_consumers_block_detach_execution(api, store, inventory):
    projects, events = inventory
    plan = api.post('/api/v1/vps/vps_one/detach-plans', json={}).json()
    response = api.post('/api/v1/vps/vps_one/detach', json={'planId': plan['planId'], 'confirmName': 'one', 'instanceDisposition': 'retain'}, headers={'Idempotency-Key': 'detach'})
    projects[0]['digest'] = 'changed-after-plan'
    worker.once(store, 'worker')
    assert store.get_job(response.json()['data']['id'])['status'] == 'needs_attention'
    assert not any((e[0] == 'uninstall' for e in events))
    assert store.host('vps_one')['status'] == 'ready'

def test_expired_detach_plan_cannot_start(api, store, inventory):
    plan = api.post('/api/v1/vps/vps_one/detach-plans', json={}).json()
    with store.engine.begin() as c:
        key = 'detach:' + plan['planId']
        raw = c.execute(select(settings.c.value).where(settings.c.key == key)).scalar_one()
        value = store.decrypt(raw)
        value['expiresAt'] = time.time() - 1
        c.execute(update(settings).where(settings.c.key == key).values(value=store.encrypt(value)))
    response = api.post('/api/v1/vps/vps_one/detach', json={'planId': plan['planId'], 'confirmName': 'one', 'instanceDisposition': 'retain'}, headers={'Idempotency-Key': 'detach'})
    assert response.status_code == 409

def test_cancel_queued_is_atomic_and_bootstrap_running_is_not_cancellable(api, store):
    job = store.enqueue('vps_one', 'vps.command', {'argv': ['true']}, 'queued')
    response = api.post('/api/v1/operations/' + job['id'] + '/cancel', json={'reason': 'user'})
    assert response.status_code == 200
    assert store.get_job(job['id'])['status'] == 'cancelled'
    assert not worker.once(store, 'worker')
    onboard = store.enqueue('vps_one', 'vps.onboard', {}, 'bootstrap')
    owner = store.claim('worker')
    response = api.post('/api/v1/operations/' + onboard['id'] + '/cancel', json={})
    assert response.status_code == 409
    assert store.get_job(onboard['id'])['status'] == 'running'

def test_running_command_cancel_requires_agent_confirmation(api, store, inventory):
    job = store.enqueue('vps_one', 'vps.command', {'argv': ['sleep', '10']}, 'running')
    store.claim('worker')
    response = api.post('/api/v1/operations/' + job['id'] + '/cancel', json={})
    assert response.status_code == 200 and response.json()['meta']['cancellationRequested']
    assert store.get_job(job['id'])['status'] == 'running'

def test_queued_detach_rechecks_expiration_before_remote_effect(api, store, inventory):
    _, events = inventory
    plan = api.post('/api/v1/vps/vps_one/detach-plans', json={}).json()
    response = api.post('/api/v1/vps/vps_one/detach', json={'planId': plan['planId'], 'confirmName': 'one', 'instanceDisposition': 'retain'}, headers={'Idempotency-Key': 'expires-in-queue'})
    identity = response.json()['data']['id']
    from platform_backend.modules.vps.repository import jobs
    with store.engine.begin() as connection:
        job = store.get_job(identity)
        payload = json.loads(job['input'])
        payload['plan']['expiresAt'] = time.time() - 1
        connection.execute(update(jobs).where(jobs.c.id == identity).values(input=json.dumps(payload)))
    events.clear()
    worker.once(store, 'worker')
    assert store.get_job(identity)['status'] == 'needs_attention'
    assert events == [] and store.host('vps_one')['status'] == 'ready'
