from platform_backend.modules.vps import state_repository as state_tables
from platform_backend.api.tests.agent_support import store, api, bridge, TOKEN
import pytest
from sqlalchemy import select
from platform_backend.modules.vps import service as state
from platform_vps_worker.agents import run_agent_job
from agent.src.modules.identity import reset_token_state

def test_controller_rotates_real_agent_and_replays_without_second_rotation(store, bridge):
    client, root = bridge
    state.ensure_agent(store, 'vps_one')
    job = store.enqueue('vps_one', 'agent.rotate-credential', {'version': '0.2.1'}, 'rotation')
    job = store.claim('worker')
    result = run_agent_job(store, job)
    assert result['credentialGeneration'] == 2
    active = store.decrypt(store.host('vps_one')['credential'])['agent_token']
    assert active != TOKEN
    assert client.get('/v1/identity', headers={'Authorization': 'Bearer ' + TOKEN}).status_code == 401
    assert client.get('/v1/identity', headers={'Authorization': 'Bearer ' + active}).status_code == 200
    assert run_agent_job(store, job)['credentialGeneration'] == 2
    with store.engine.connect() as c:
        raw = ''.join((str(dict(r)) for r in c.execute(select(state_tables.audit_events)).mappings()))
    assert active not in raw and TOKEN not in raw

def test_controller_revoke_blocks_agent_and_persists_status(store, bridge, api):
    job = store.enqueue('vps_one', 'agent.revoke', {'version': '0.2.1'}, 'revoke')
    job = store.claim('worker')
    assert run_agent_job(store, job)['revoked']
    client, _ = bridge
    assert client.get('/v1/system', headers={'Authorization': 'Bearer ' + TOKEN}).status_code == 401
    record = state.get_agent(store, 'vps_one')
    assert record['status'] == 'revoked'
    response = api.post('/api/v1/vps/vps_one/agent/check', json={}, headers={'If-Match': f'"{record['revision']}"', 'Idempotency-Key': 'check'})
    assert response.status_code == 409
    state.observe_agent(store, 'vps_one', {'identity': record['remote_identity'], 'version': '0.2.1'})
    assert state.get_agent(store, 'vps_one')['status'] == 'revoked'

def test_failed_agent_action_records_safe_step_events(store, monkeypatch):

    class Broken:

        def __init__(self, *args):
            pass

        def request(self, *args):
            raise RuntimeError('private-provider-token-should-not-escape')

        def close(self):
            pass
    monkeypatch.setattr('platform_vps_worker.agents.AgentClient', Broken)
    job = store.enqueue('vps_one', 'agent.check', {'version': '0.2.1'}, 'bad')
    job = store.claim('worker')
    with pytest.raises(RuntimeError):
        run_agent_job(store, job)
    with store.engine.connect() as c:
        rows = list(c.execute(select(state_tables.step_events)).mappings())
    assert rows[-1]['status'] == 'needs_attention'
    assert 'private-provider-token' not in str(rows)

def test_upgrade_uses_pinned_bootstrap_and_durable_spec_callback(store, bridge, monkeypatch):
    called = []

    def install(host, config):
        assert config['agent_version'] == '0.2.2'
        saved = config['_persist_spec'](host['id'], {'hostId': host['id'], 'generation': 10, 'agent': {'token': host['agent_token']}})
        called.append(saved)
        return {'agent_url': 'http://agent'}
    monkeypatch.setattr('platform_vps_worker.bootstrap.bootstrap_host', install)
    job = store.enqueue('vps_one', 'agent.upgrade', {'version': '0.2.2'}, 'upgrade')
    job = store.claim('worker')
    assert run_agent_job(store, job)['observedVersion'] == '0.2.2'
    assert called[0]['generation'] == 1
    assert state.get_agent(store, 'vps_one')['desired_generation'] == 1

def test_explicit_ssh_reenrollment_accepts_replacement_agent_identity(store, bridge, monkeypatch):
    client, path = bridge
    original = state.ensure_agent(store, 'vps_one')
    from sqlalchemy import update
    with store.engine.begin() as connection:
        connection.execute(update(state_tables.agents).where(state_tables.agents.c.host_id == 'vps_one').values(remote_identity='lost-device-identity', status='revoked', desired_status='revoked'))

    def install(host, config):
        reset_token_state(path, host['agent_token'])
        return {'agent_url': 'http://agent'}
    monkeypatch.setattr('platform_vps_worker.bootstrap.bootstrap_host', install)
    job = store.enqueue('vps_one', 'agent.re-enroll', {'version': '0.2.2'}, 'replacement')
    claimed = store.claim('worker')
    result = run_agent_job(store, claimed)
    assert result['remoteIdentity'] != 'lost-device-identity'
    assert result['desiredStatus'] == 'active'
