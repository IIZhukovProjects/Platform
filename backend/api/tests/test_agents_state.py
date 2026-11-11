from platform_backend.modules.vps import state_repository as state_tables
from .agent_support import store, api, TOKEN
import pytest
from sqlalchemy import select
from platform_backend.modules.vps import service as state
TOKEN = 'agent-test-token-long-enough-for-controller'
NEW = 'new-agent-test-token-long-enough-for-rotation'
ADMIN = 'controller-admin-test-token'

def test_immutable_config_projection_encrypts_unknown_and_known_secrets(store, api):
    agent = state.ensure_agent(store, 'vps_one')
    spec = {'profile': 'base', 'network': {'meshIp': '10.77.0.1', 'privateKey': 'private-key-value', 'peers': [{'publicKey': 'public-safe', 'secret': 'bad'}]}, 'agent': {'version': '0.2.0', 'token': 'never-show-token'}, 'innocent': 'actually-a-secret', 'environment': {'DB_URL': 'secret-url'}}
    snapshot = state.set_desired(store, 'vps_one', spec, agent['revision'])
    assert snapshot['generation'] == 1
    assert snapshot['spec']['profile'] == 'base'
    state.mark_applied(store, 'vps_one', 1)
    with pytest.raises(ValueError):
        state.set_desired(store, 'vps_one', {}, agent['revision'])
    with store.engine.connect() as c:
        row = c.execute(select(state_tables.configs)).mappings().one()
    assert store.decrypt(row['encrypted_spec']) == {**spec, 'generation': 1}
    response = api.get('/api/v1/agents/' + agent['id'] + '/configuration-versions')
    assert response.status_code == 200
    for secret in ('private-key-value', 'never-show-token', 'actually-a-secret', 'secret-url'):
        assert secret not in response.text and secret not in row['public_spec']
    assert response.json()['items'][0]['spec']['network']['peers'][0]['publicKey'] == 'public-safe'

def test_lifecycle_api_ifmatch_idempotency_and_no_secrets(api, store):
    current = api.get('/api/v1/vps/vps_one/agent').json()
    headers = {'If-Match': '"1"', 'Idempotency-Key': 'one'}
    first = api.post('/api/v1/vps/vps_one/agent/check', json={}, headers=headers)
    assert first.status_code == 202
    assert api.post('/api/v1/vps/vps_one/agent/check', json={}, headers=headers).json()['data']['id'] == first.json()['data']['id']
    assert api.post('/api/v1/vps/vps_one/agent/restart', json={}, headers={'If-Match': '"1"', 'Idempotency-Key': 'stale'}).status_code == 412
    assert api.post('/api/v1/vps/vps_one/agent/upgrade', json={'version': '999'}, headers={'If-Match': '"2"', 'Idempotency-Key': 'bad'}).status_code == 422
    assert TOKEN not in api.get('/api/v1/agents').text
    assert 'never-show-this-password' not in api.get('/api/v1/agents').text
    assert api.get('/api/v1/agents', headers={'Authorization': 'wrong'}).status_code == 401

def test_revoke_intent_is_durable_before_remote_contact(api, store):
    api.get('/api/v1/vps/vps_one/agent')
    response = api.post('/api/v1/vps/vps_one/agent/revoke', json={}, headers={'If-Match': '"1"', 'Idempotency-Key': 'revocation-intent'})
    assert response.status_code == 202
    record = state.get_agent(store, 'vps_one')
    assert record['desired_status'] == 'revoked' and record['status'] != 'revoked'
    assert state.public_agent(record)['desiredStatus'] == 'revoked'
