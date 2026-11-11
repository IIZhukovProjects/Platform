from platform_backend.modules.delivery.service import project_records
"""DNS lifecycle checks use private agent HTTP; SSH is forbidden after enrollment."""
from copy import deepcopy
import base64
import pytest
from platform_backend.api.tests.support import store, api
from platform_vps_worker import worker
from platform_vps_worker import bootstrap

@pytest.fixture
def network(store):
    value = {'mesh_hub_ip': '10.77.0.1', 'hub_host': {'id': 'vps_one', 'ssh_host': '192.0.2.1'}, 'dns_domain': 'platform.internal', 'dns_records': {'one.vps.platform.internal': '10.77.0.1'}}
    value['host_specs'] = {'vps_one': {'hostId': 'vps_one', 'generation': 1, 'network': {'address': '10.77.0.1/24', 'privateKey': base64.b64encode(b'a' * 32).decode(), 'hub': True}, 'dns': {'serve': True, 'records': deepcopy(value['dns_records'])}, 'agent': {'bind': '10.77.0.1', 'token': 'agent-test-token-private-dns-12345'}}}
    store.save_network(value)
    return value

@pytest.fixture
def publication(monkeypatch):
    calls = []

    def connect(*args, **kwargs):
        pytest.fail('Normal DNS publication must never open SSH')

    def publish(config, host_id, spec, store=None):
        assert host_id == 'vps_one'
        assert spec['agent']['bind'] == '10.77.0.1'
        assert spec['dns']['serve'] is True
        calls.append({'dns_records': deepcopy(spec['dns']['records'])})
        return {'phase': 'applied'}
    monkeypatch.setattr(bootstrap, '_connect', connect)
    monkeypatch.setattr(bootstrap, '_http_apply', publish)
    return calls

def agent(monkeypatch, status):

    class Client:

        def __init__(self, url, token):
            pass

        def request(self, method, path, data=None):
            return {'status': status, 'exitCode': 0 if status == 'succeeded' else 1}

        def close(self):
            pass
    monkeypatch.setattr(worker, 'AgentClient', Client)


def test_down_removes_only_owned_names_after_success(store, api, network, publication, monkeypatch):
    network['dns_records'].update({'api.demo.apps.platform.internal': '10.77.0.1', 'api.other.apps.platform.internal': '10.77.0.1', 'custom.demo.platform.internal': '10.77.0.1'})
    network['dns_record_owners'] = {'api.demo.apps.platform.internal': 'vps_one/demo', 'api.other.apps.platform.internal': 'vps_one/other', 'custom.demo.platform.internal': 'vps_one/demo'}
    store.save_network(network)
    agent(monkeypatch, 'succeeded')
    response = api.post('/api/v1/vps/vps_one/projects/demo/down', json={}, headers={'Idempotency-Key': 'down'})
    assert response.status_code == 202
    worker.once(store, 'worker')
    records = store.network()['dns_records']
    assert 'api.demo.apps.platform.internal' not in records
    assert 'custom.demo.platform.internal' not in records
    assert 'api.other.apps.platform.internal' in records
    assert 'one.vps.platform.internal' in records
    assert publication

def test_failed_down_preserves_dns(store, api, network, publication, monkeypatch):
    network['dns_records']['api.demo.apps.platform.internal'] = '10.77.0.1'
    network['dns_record_owners'] = {'api.demo.apps.platform.internal': 'vps_one/demo'}
    store.save_network(network)
    agent(monkeypatch, 'failed')
    api.post('/api/v1/vps/vps_one/projects/demo/down', json={}, headers={'Idempotency-Key': 'down'})
    worker.once(store, 'worker')
    assert 'api.demo.apps.platform.internal' in store.network()['dns_records']
    assert not publication

def test_manual_record_requires_app_domain_and_allocated_ip(api, store, network, publication):
    for body in [{'name': 'one.vps.platform.internal', 'ip': '10.77.0.1'}, {'name': 'api.custom.apps.platform.internal', 'ip': '10.77.0.99'}, {'name': 'x.example.com', 'ip': '10.77.0.1'}]:
        assert api.post('/api/v1/network/records', json=body, headers={'Idempotency-Key': 'bad'}).status_code == 422
    response = api.post('/api/v1/network/records', json={'name': 'api.custom.apps.platform.internal', 'ip': '10.77.0.1'}, headers={'Idempotency-Key': 'record'})
    assert response.status_code == 202, response.text
    identity = response.json()['data']['id']
    assert store.get_job(identity)['kind'] == 'network.dns'
    worker.once(store, 'worker')
    assert store.get_job(identity)['status'] == 'succeeded'
    assert publication[-1]['dns_records']['api.custom.apps.platform.internal'] == '10.77.0.1'

def test_project_ids_validated_by_controller_before_proxy_or_enqueue(api):
    assert api.get('/api/v1/vps/vps_one/projects/invalid.name').status_code == 422

def test_normalization_collision_is_rejected():
    with pytest.raises(ValueError, match='collide'):
        project_records({'mesh_ip': '10.77.0.3'}, 'demo', {'services': {'api_server': {}, 'api-server': {}}})
