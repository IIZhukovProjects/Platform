from unittest.mock import Mock, patch
import pytest
from platform_backend.infrastructure.ssh import SSHError as BootstrapError, connect_ssh as _connect

def test_private_key_cannot_read_local_file(tmp_path):
    path = tmp_path / 'key'
    path.write_text('private')
    with patch('platform_backend.infrastructure.ssh.paramiko.SSHClient') as client:
        with pytest.raises(BootstrapError, match='Unsupported SSH'):
            _connect({'ssh_host': 'example.com', 'private_key': str(path)}, tmp_path / 'state')
        client.return_value.connect.assert_not_called()

def test_explicit_pin_is_checked_before_auth_even_with_local_cache(tmp_path):
    from unittest.mock import Mock
    import paramiko
    key = paramiko.RSAKey.generate(1024)
    (tmp_path / 'known_hosts').write_text('cached-material-is-not-authoritative')
    client = Mock()

    def connect(**kwargs):
        policy = client.set_missing_host_key_policy.call_args.args[0]
        policy.missing_host_key(client, 'example.com', key)
        pytest.fail('A mismatched key must reject before authentication')
    client.connect.side_effect = connect
    with patch('platform_backend.infrastructure.ssh.paramiko.SSHClient', return_value=client):
        with pytest.raises(BootstrapError, match='fingerprint mismatch'):
            _connect({'ssh_host': 'example.com', 'password': 'test-only', 'expected_fingerprint': 'SHA256:wrong'}, tmp_path)
    client.load_host_keys.assert_not_called()
    client.close.assert_called_once()
