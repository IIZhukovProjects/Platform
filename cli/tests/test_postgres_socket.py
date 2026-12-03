import pytest
from platform_cli.postgres_socket import AdminSocketError, forward_admin_socket


@pytest.mark.parametrize('arguments', [{'instance_id': '../other'}, {'instance_id': 'invalid;cmd'},
    {'instance_id': 'valid', 'remote_port': True}, {'instance_id': 'valid', 'remote_port': 65536},
    {'instance_id': 'valid', 'data_uid': True}])
def test_invalid_scope_never_opens_ssh_or_socket(arguments):
    with pytest.raises(AdminSocketError):
        with forward_admin_socket(None, **arguments):
            pytest.fail('Invalid socket scope was accepted')
