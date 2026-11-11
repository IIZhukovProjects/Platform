import pytest
import base64, hashlib
from unittest.mock import patch
import paramiko
from platform_backend.api.tests.support import store, api
from platform_vps_worker.connections import run_check

def fixture_key():
    key = paramiko.RSAKey.generate(1024)
    return {'fingerprint': 'SHA256:' + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip('='), 'type': key.get_name(), 'data': key.get_base64()}

def test_discovery_confirm_one_use_and_private_credential_preserved(api, store):
    key = fixture_key()
    with patch('platform_backend.modules.vps.connections.inspect_key', return_value=key):
        checked = run_check(store, {'host_id': 'vps_one'})
        response = api.post('/api/v1/vps/vps_one/host-key-confirmations', json={'challengeId': checked['challengeId'], 'fingerprint': key['fingerprint']})
        assert response.status_code == 200, response.text
        assert 'private-password' not in response.text
        assert store.decrypt(store.host('vps_one')['credential'])['password'] == 'private-password'
        assert api.post('/api/v1/vps/vps_one/host-key-confirmations', json={'challengeId': checked['challengeId'], 'fingerprint': key['fingerprint']}).status_code == 404
        assert (store.state_dir / 'known_hosts').exists()

def test_host_key_change_after_challenge_is_rejected(api, store):
    key = fixture_key()
    with patch('platform_backend.modules.vps.connections.inspect_key', return_value=key):
        checked = run_check(store, {'host_id': 'vps_one'})
    with patch('platform_backend.modules.vps.connections.inspect_key', return_value={**key, 'fingerprint': 'SHA256:other'}):
        assert api.post('/api/v1/vps/vps_one/host-key-confirmations', json={'challengeId': checked['challengeId'], 'fingerprint': key['fingerprint']}).status_code == 409

def test_connection_change_invalidates_trust_and_does_not_return_password(api, store):
    response = api.patch('/api/v1/vps/vps_one/connection', json={'host': 'new.example.com', 'password': 'new-private-password'}, headers={'If-Match': '"1"'})
    assert response.status_code == 200, response.text
    assert response.json()['hostKeyConfirmationRequired'] is True
    assert 'new-private-password' not in response.text
    private = store.decrypt(store.host('vps_one')['credential'])
    assert private['password'] == 'new-private-password' and private['host_key_confirmation_required'] is True
    from platform_backend.infrastructure.ssh import connect_ssh as _connect, SSHError as BootstrapError
    import pytest
    with pytest.raises(BootstrapError, match='Confirm SSH host key'):
        _connect(private, store.state_dir)
    assert api.patch('/api/v1/vps/vps_one/connection', json={'port': 22}, headers={'If-Match': '"1"'}).status_code == 412

def test_concurrent_rotation_during_confirmation_is_not_overwritten(api, store):
    key = fixture_key()
    with patch('platform_backend.modules.vps.connections.inspect_key', return_value=key):
        checked = run_check(store, {'host_id': 'vps_one'})

    def changed(*args):
        credential = store.decrypt(store.host('vps_one')['credential'])
        credential['agent_token'] = 'rotated-token-that-must-survive'
        store.save_host('vps_one', credential=store.encrypt(credential))
        return key
    with patch('platform_backend.modules.vps.connections.inspect_key', side_effect=changed):
        response = api.post('/api/v1/vps/vps_one/host-key-confirmations', json={'challengeId': checked['challengeId'], 'fingerprint': key['fingerprint']})
    assert response.status_code == 412
    assert store.decrypt(store.host('vps_one')['credential'])['agent_token'] == 'rotated-token-that-must-survive'
    with patch('platform_backend.modules.vps.connections.inspect_key', return_value=key):
        assert api.post('/api/v1/vps/vps_one/host-key-confirmations', json={'challengeId': checked['challengeId'], 'fingerprint': key['fingerprint']}).status_code == 200

@pytest.fixture(autouse=True)
def shared_connection_probe(monkeypatch):
    from platform_backend.modules.vps import connections
    from platform_vps_worker import connections as execution
    monkeypatch.setattr(execution, 'inspect_key', lambda *args: connections.inspect_key(*args))
