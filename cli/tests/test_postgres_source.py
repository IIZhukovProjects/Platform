import pytest

from platform_cli.postgres_source import SourceFenceError, network_fence_content


def test_network_fence_preserves_original_policy_and_does_not_add_local_trust():
    original = b'local all all peer\nhost replication standby 10.77.0.4/32 scram-sha-256\n'
    result = network_fence_content(original, plan_hash='a' * 64)
    assert result == (b'# platform-primary-move:' + b'a' * 64 + b'\n'
                      b'host all all 0.0.0.0/0 reject\nhost all all ::/0 reject\n' + original)
    assert b'trust' not in result


@pytest.mark.parametrize('original,plan_hash', [(b'', 'a' * 64), (b'bad\x00hba', 'a' * 64),
    (b'# platform-primary-move:other\n', 'a' * 64), (b'local all all peer\n', None),
    (b'local all all peer\n', 'a' * 63)])
def test_hba_replay_or_invalid_scope_is_refused(original, plan_hash):
    with pytest.raises(SourceFenceError):
        network_fence_content(original, plan_hash=plan_hash)
