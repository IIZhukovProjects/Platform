from platform_backend.modules.vps import state_repository as state_tables
from .configuration_support import api, initial_configuration, revision
'Real VPS desired/observed contract tests; no SSH or OS mutations.'
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from sqlalchemy import update
from platform_backend.api.tests.agent_support import store, TOKEN
from platform_backend.modules.vps import service as state

def test_configuration_and_history_are_public_secret_free_snapshots(api, store, initial_configuration):
    config = api.get('/api/v1/vps/vps_one/configuration')
    history = api.get('/api/v1/vps/vps_one/configuration-versions')
    assert config.status_code == history.status_code == 200
    assert config.json()['desiredGeneration'] == config.json()['appliedGeneration'] == 1
    assert config.json()['desired']['spec']['agent']['token'] == '<redacted>'
    assert history.json()['items'][0]['spec']['network']['privateKey'] == '<redacted>'
    for response in (config, history):
        assert TOKEN not in response.text
        assert initial_configuration['network']['privateKey'] not in response.text
        assert 'never-show-this-password' not in response.text
    assert history.json()['items'][0]['generation'] == 1
    assert api.get('/api/v1/vps/vps_one/configuration-versions?limit=101').status_code == 422
    assert api.get('/api/v1/vps/missing/configuration').status_code == 404
    assert api.get('/api/v1/vps/vps_one/configuration', headers={'Authorization': 'bad'}).status_code == 401

def test_configuration_put_idempotency_and_revision(api, store, initial_configuration):
    before = revision(api)
    headers = {'If-Match': f'"{before}"', 'Idempotency-Key': 'profile-one'}
    first = api.put('/api/v1/vps/vps_one/configuration', json={'terminalEnabled': False}, headers=headers)
    assert first.status_code == 202, first.text
    assert revision(api) == before + 1
    repeat = api.put('/api/v1/vps/vps_one/configuration', json={'terminalEnabled': False}, headers=headers)
    assert repeat.status_code == 202 and repeat.json()['data']['id'] == first.json()['data']['id']
    conflict = api.put('/api/v1/vps/vps_one/configuration', json={'terminalEnabled': True}, headers=headers)
    assert conflict.status_code == 409
    stale = api.put('/api/v1/vps/vps_one/configuration', json={}, headers={'If-Match': f'"{before}"', 'Idempotency-Key': 'another'})
    assert stale.status_code == 412
    assert len([job for job in store.list_jobs() if job['kind'] == 'vps.configure']) == 1
    assert state.get_agent(store, 'vps_one')['applied_generation'] == 1
    events = api.get('/api/v1/vps/vps_one/audit-events').json()['items']
    assert len([event for event in events if event['action'] == 'configuration.requested']) == 1

def test_concurrent_configuration_requests_have_one_winner(api, store, initial_configuration):
    before = revision(api)

    def request(index):
        return api.put('/api/v1/vps/vps_one/configuration', json={'terminalEnabled': bool(index)}, headers={'If-Match': f'"{before}"', 'Idempotency-Key': 'concurrent-' + str(index)})
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(request, range(2)))
    assert sorted((r.status_code for r in responses)) == [202, 412]
    pending = [job for job in store.list_jobs() if job['kind'] == 'vps.configure' and job['status'] == 'queued']
    assert len(pending) == 1
    assert revision(api) == before + 1

def test_revocation_intent_blocks_all_execution_and_real_terminal(api, store, initial_configuration):
    record = state.get_agent(store, 'vps_one')
    with store.engine.begin() as c:
        c.execute(update(state_tables.agents).where(state_tables.agents.c.host_id == 'vps_one').values(desired_status='revoked'))
    common = {'Idempotency-Key': 'blocked', 'If-Match': f'"{record['revision']}"'}
    for method, path, payload in [('post', '/api/v1/vps/vps_one/commands', {'argv': ['true']}), ('post', '/api/v1/vps/vps_one/prepare', {}), ('put', '/api/v1/vps/vps_one/configuration', {}), ('post', '/api/v1/terminal-sessions', {'vpsId': 'vps_one', 'columns': 80, 'rows': 24})]:
        response = getattr(api, method)(path, json=payload, headers=common)
        assert response.status_code == 409, (path, response.status_code, response.text)
    assert api.post('/api/v1/vps/vps_one/projects/demo/down', json={}, headers=common).status_code == 404
    assert api.get('/api/v1/vps/vps_one/routes').status_code == 409
    assert api.get('/api/v1/vps/vps_one/configuration/status').status_code == 409
    assert store.list_jobs() == []

def test_operation_steps_and_audit_use_real_state_and_no_secrets(api, store):
    job = store.enqueue('vps_one', 'vps.observe', {}, 'timeline')
    state.step(store, job['id'], 'observe', 'running', details={'token': 'do-not-leak'})
    state.step(store, job['id'], 'observe', 'succeeded', details={'observed': True})
    state.audit(store, 'vps_one', 'vps.observe', operation_id=job['id'], details={'password': 'do-not-leak'})
    response = api.get('/api/v1/operations/' + job['id'] + '/steps')
    assert response.status_code == 200
    assert [row['status'] for row in response.json()['items']] == ['running', 'succeeded']
    assert 'do-not-leak' not in response.text
    audit = api.get('/api/v1/vps/vps_one/audit-events')
    assert audit.status_code == 200 and 'do-not-leak' not in audit.text
    assert audit.json()['items'][0]['operationId'] == job['id']
    assert api.get('/api/v1/operations/missing/steps').status_code == 404

def test_public_configuration_can_be_edited_without_redacted_package_flags(api, store, initial_configuration):
    with store.engine.begin() as connection:
        connection.execute(update(state_tables.configs).values(public_spec='{"packages":{"nginx":"<redacted>"}}'))
    response = api.get('/api/v1/vps/vps_one/configuration')
    desired = response.json()['desired']['spec']
    assert type(desired['packages']['nginx']) is bool
    assert desired['agent']['token'] == '<redacted>'
    editable = {key: desired[key] for key in ('packages', 'ingress')}
    editable['terminalEnabled'] = desired['agent']['terminalEnabled']
    accepted = api.put('/api/v1/vps/vps_one/configuration', json=editable, headers={'If-Match': '"' + str(response.json()['revision']) + '"', 'Idempotency-Key': 'edit-public-spec'})
    assert accepted.status_code == 202, accepted.text

def test_hub_dns_cannot_be_disabled_by_invalid_profile(api, store, initial_configuration):
    response = api.put('/api/v1/vps/vps_one/configuration', json={'packages': {'docker': True, 'compose': True, 'wireguard': True, 'dns': False, 'nginx': True}}, headers={'If-Match': '"' + str(revision(api)) + '"', 'Idempotency-Key': 'disable-hub-dns'})
    assert response.status_code == 422
    assert state.get_agent(store, 'vps_one')['desired_generation'] == 1
    assert store.list_jobs() == []

def test_disabled_terminal_is_not_advertised_and_gets_no_connect_grant(api, store, initial_configuration):
    spec = deepcopy(initial_configuration)
    spec['agent']['terminalEnabled'] = False
    state.persist_spec(store, 'vps_one', spec)
    host = api.get('/api/v1/vps/vps_one').json()['entities']['vps']['vps_one']
    assert 'terminal.create' not in host['allowedActions']
    response = api.post('/api/v1/terminal-sessions', json={'vpsId': 'vps_one'})
    assert response.status_code == 409 and 'connectToken' not in response.text
