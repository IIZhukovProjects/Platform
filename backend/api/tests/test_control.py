from platform_backend.modules.vps import state_repository as state_tables
from platform_backend.api.tests.support import store, api, bridge
import pytest
from sqlalchemy import update
from platform_vps_worker import worker
TOKEN = 'control-token-test-not-a-production-secret'
AGENT_TOKEN = 'agent-token-test-not-a-production-secret'

def test_auth_and_error_do_not_leak_credentials(api):
    response = api.get('/api/v1/vps', headers={'Authorization': TOKEN})
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'UNAUTHENTICATED'
    response = api.get('/api/v1/vps/vps_one')
    assert 'private-password' not in response.text and AGENT_TOKEN not in response.text
    value = response.json()['entities']['vps']['vps_one']
    assert value['capacity'] is None and value['os'] is None
    assert value['providerIntegrationId'] is None
    assert api.get('/api/v1/vps/missing').json()['error']['code'] == 'NOT_FOUND'

def test_observation_and_canonical_vps(api, store, bridge):
    store.enqueue('vps_one', 'vps.observe', {}, 'obs')
    assert worker.once(store, 'worker')
    value = api.get('/api/v1/vps/vps_one').json()['entities']['vps']['vps_one']
    assert value['capacity']['memoryBytes'] > 0
    assert value['usage']['memoryUsedBytes'] > 0
    assert value['os']['name']
    assert value['availability'] == 'reachable'
    from platform_backend.modules.vps.models import Vps
    Vps.model_validate(value)
    from platform_backend.modules.system.models import Operation
    operation = api.get('/api/v1/operations').json()['entities']['operations']
    Operation.model_validate(next(iter(operation.values())))

def test_log_scope_and_validation(api, store):
    identity = store.enqueue('different_host', 'vps.command', {}, 'different')['id']
    assert api.get('/api/v1/vps/vps_one/commands/' + identity).status_code == 404
    assert api.get('/api/v1/vps/vps_one/commands/id/logs?cursor=-1').status_code == 422
    response = api.post('/api/v1/vps/vps_one/commands', json={'argv': []}, headers={'Idempotency-Key': 'bad'})
    assert response.status_code == 422 and response.json()['error']['code'] == 'VALIDATION_FAILED'

def test_add_host_and_operation_are_one_transaction(api, store, monkeypatch):

    def fail(*args, **kwargs):
        assert kwargs.get('connection') is not None
        raise RuntimeError('injected enqueue failure')
    monkeypatch.setattr(store, 'enqueue', fail)
    with pytest.raises(RuntimeError, match='injected'):
        api.post('/api/v1/vps', json={'name': 'atomic-host', 'ssh': {'host': '192.0.2.2', 'password': 'test-only-password'}}, headers={'Idempotency-Key': 'atomic'})
    assert not any((h['name'] == 'atomic-host' for h in store.list_hosts()))

def test_onboarding_replay_is_not_limited_to_recent_operations(api, store):
    body = {'name': 'old-request', 'ssh': {'host': '192.0.2.2', 'password': 'test-only-password'}}
    original = api.post('/api/v1/vps', json=body, headers={'Idempotency-Key': 'original'})
    assert original.status_code == 202
    identity = original.json()['data']['id']
    host_id = store.get_job(identity)['host_id']
    for n in range(105):
        store.enqueue(host_id, 'vps.command', {'argv': ['true']}, str(n))
    replay = api.post('/api/v1/vps', json=body, headers={'Idempotency-Key': 'original'})
    assert replay.status_code == 202 and replay.json()['data']['id'] == identity

def test_operation_read_exposes_durable_step_progress_and_retry_schedule(api, store):
    from platform_backend.modules.vps.service import step
    identity = store.enqueue('vps_one', 'vps.command', {'argv': ['true']}, 'step-progress')['id']
    job = store.claim('worker')
    step(store, identity, 'execute', 'running', attempt=job['fence'])
    running = api.get('/api/v1/operations/' + identity).json()['entities']['operations'][identity]
    assert running['steps'][0]['key'] == 'execute'
    assert running['progress']['currentStepId'] == running['steps'][0]['id']
    assert running['cancellation']['safePointAvailable'] is True
    step(store, identity, 'execute', 'failed', attempt=job['fence'], details={'code': 'CONNECT_FAILED'})
    assert store.retry(job, 30, 'ConnectError')
    queued = api.get('/api/v1/operations/' + identity).json()['entities']['operations'][identity]
    assert queued['nextAttemptAt'] and queued['error']['retryable']
    assert queued['steps'][0]['error']['code'] == 'CONNECT_FAILED'

def test_vps_actions_reflect_maintenance_revocation_and_detach(api, store):

    def actions():
        return api.get('/api/v1/vps/vps_one').json()['entities']['vps']['vps_one']['allowedActions']
    assert {'vps.command', 'terminal.create'} <= set(actions())
    assert api.patch('/api/v1/vps/vps_one', json={'maintenance': True}, headers={'If-Match': '"1"'}).status_code == 200
    assert 'vps.deploy' not in actions() and 'vps.command' in actions()
    # Enrollment belongs to a mutation, never to the preceding list/detail GET.
    state_tables.ensure_agent(store, 'vps_one')
    with store.engine.begin() as connection:
        connection.execute(update(state_tables.agents).where(state_tables.agents.c.host_id == 'vps_one').values(desired_status='revoked'))
    assert not {'vps.command', 'vps.prepare', 'terminal.create', 'vps.deploy'} & set(actions())
    store.save_host('vps_one', status='detached')
    assert actions() == ['vps.read']

def test_registration_replay_survives_rename_and_rejects_different_input(api, store):
    body = {'name': 'durable-import', 'labels': {'role': 'agent'}, 'ssh': {'host': '192.0.2.5', 'password': 'private-original-password'}}
    headers = {'Idempotency-Key': 'durable-registration'}
    first = api.post('/api/v1/vps', json=body, headers=headers)
    assert first.status_code == 202, first.text
    operation = first.json()['data']['id']
    identity = store.get_job(operation)['host_id']
    assert api.patch('/api/v1/vps/' + identity, json={'name': 'renamed-import', 'labels': {'role': 'changed'}}, headers={'If-Match': '"1"'}).status_code == 200
    replay = api.post('/api/v1/vps', json=body, headers=headers)
    assert replay.status_code == 202 and replay.json()['data']['id'] == operation
    assert api.post('/api/v1/vps', json={**body, 'name': 'another'}, headers=headers).status_code == 409
    with store.engine.connect() as connection:
        from platform_backend.modules.vps.repository import settings
        row = connection.execute(settings.select().where(settings.c.key.startswith('vps-create:'))).mappings().one()
    assert 'private-original-password' not in row['value']
    assert 'private-original-password' not in first.text

def test_vps_filters_and_cursor_use_real_inventory(api, store):
    assert len(api.get('/api/v1/vps?preparationState=ready').json()['data']) == 1
    assert api.get('/api/v1/vps?preparationState=failed').json()['data'] == []
    assert api.get('/api/v1/vps?preparationState=invented').status_code == 422
    assert api.get('/api/v1/vps?labels=invalid').status_code == 422
    assert api.patch('/api/v1/vps/vps_one', json={'labels': {'role': 'agent'}}, headers={'If-Match': '"1"'}).status_code == 200
    assert len(api.get('/api/v1/vps?labels=role=agent').json()['data']) == 1
    assert api.get('/api/v1/vps?labels=role=other').json()['data'] == []
    assert api.get('/api/v1/vps?cursor=vps_one').json()['data'] == []

def test_agent_resource_errors_are_not_misreported_as_network_failures(api, monkeypatch):
    from platform_backend.infrastructure.vps.client import AgentHTTPError

    class Client:

        def __init__(self, *args):
            pass

        def request(self, *args, **kwargs):
            raise AgentHTTPError(404)

        def close(self):
            pass
    monkeypatch.setattr('platform_backend.infrastructure.vps.client.AgentClient', Client)
    assert api.get('/api/v1/vps/vps_one/projects/missing').status_code == 404


def test_experimental_vps_deploy_is_removed(api, store):
    response = api.post('/api/v1/vps/vps_one/projects/demo/deploy', json={'compose': {'services': {}}}, headers={'Idempotency-Key': 'removed-deploy'})
    assert response.status_code == 404
    assert not store.list_jobs()
    value = api.get('/api/v1/vps/vps_one').json()['entities']['vps']['vps_one']
    assert 'vps.deploy' not in value['allowedActions']
