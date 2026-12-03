from copy import deepcopy
from hashlib import sha256
import json
import os
import pytest
from platform_cli import postgres_host as host


def root_with_hba(tmp_path):
    root = tmp_path / 'instance'
    root.mkdir(mode=0o700)
    (root / 'data').mkdir(mode=0o700)
    path = root / 'data/pg_hba.conf'
    path.write_bytes(b'local all all peer\n')
    path.chmod(0o600)
    return root, path


def test_hba_cas_retains_owner_and_original_bytes_and_reconciles_same_content(tmp_path):
    root, path = root_with_hba(tmp_path)
    original = path.read_bytes()
    desired = b'host all all 0.0.0.0/0 reject\n' + original
    args = dict(expected_hash=sha256(original).hexdigest(), desired=desired, data_uid=os.getuid())
    assert not host.checked_hba_replace(root, **args)['alreadyMatched']
    assert host.checked_hba_replace(root, **args)['alreadyMatched']
    assert path.read_bytes() == desired and path.stat().st_uid == os.getuid()
    assert path.stat().st_mode & 0o777 == 0o600


def test_hba_drift_or_symlink_never_overwrites_an_unrelated_file(tmp_path):
    root, path = root_with_hba(tmp_path)
    with pytest.raises(host.HostActionError, match='changed'):
        host.checked_hba_replace(root, expected_hash='a'*64, desired=b'new\n', data_uid=os.getuid())
    outside = tmp_path / 'outside'
    outside.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(outside)
    with pytest.raises(host.HostActionError, match='symlink'):
        host.checked_hba_replace(root, expected_hash=sha256(outside.read_bytes()).hexdigest(),
                                 desired=b'new\n', data_uid=os.getuid())
    assert outside.read_bytes() == b'local all all peer\n'


def pg_container(root):
    return {'Id': 'a'*64, 'Image': 'sha256:'+'1'*64, 'Created': 'created',
            'Config': {'Cmd': ['postgres'], 'Labels': {'com.docker.compose.project': 'legacy-project'}},
            'HostConfig': {'RestartPolicy': {'Name': 'unless-stopped', 'MaximumRetryCount': 0}},
            'Mounts': [{'Type': 'bind', 'Source': str(root/'data'), 'Destination': '/var/lib/postgresql/data', 'RW': True}],
            'State': {'Running': True, 'Paused': False, 'Restarting': False, 'StartedAt': 'original',
                      'Status': 'running', 'ExitCode': 0}}


class Docker:
    def __init__(self, row):
        self.row, self.calls, self.pending = row, [], False

    def __call__(self, *args):
        self.calls.append(args)
        if args[:2] == ('docker', 'inspect'):
            return json.dumps([self.row])
        if args[:2] == ('docker', 'update'):
            self.row['HostConfig']['RestartPolicy'] = {'Name': 'no', 'MaximumRetryCount': 0}
        elif args[:2] == ('docker', 'stop'):
            if self.pending:
                raise host.HostActionError('Stop is pending')
            self.row['State'].update(Running=False, Status='exited')
        else:
            raise AssertionError('Unexpected container mutation')
        return self.row['Id']


def stop_fixture(tmp_path, monkeypatch):
    root, _ = root_with_hba(tmp_path)
    (root/'fence').write_text('41000003')
    (root/'fence').chmod(0o600)
    docker = Docker(pg_container(root))
    captured = host.capture_container('a'*64, docker)
    proof = dict(state='shut down', systemIdentifier='7708026981054193700', timeline=1,
                 checkpointLsn='0/3000', controlHash='c'*64)
    reads = []
    monkeypatch.setattr(host, 'read_stopped_control', lambda *args, **kwargs: reads.append(args) or proof)
    args = dict(plan_hash='b'*64, operation_key='d'*64, cluster_generation=41, expected_fence=41000003,
                system_identifier='7708026981054193700', expected_timeline=1, runner=docker)
    return root, docker, captured, args, reads


def test_exact_legacy_project_container_is_fenced_and_stopped_without_force_kill(tmp_path, monkeypatch):
    root, docker, captured, args, reads = stop_fixture(tmp_path, monkeypatch)
    result = host.fence_stop_postgres(root, captured, **args)
    assert result['restartDisabled'] and result['nativeFence'] == 42000000 and reads
    assert ('docker', 'stop', '--time', '-1', 'a'*64) in docker.calls
    assert docker.row['HostConfig']['RestartPolicy']['Name'] == 'no'
    before = len(docker.calls)
    host.fence_stop_postgres(root, captured, **args)
    assert not any(c[1] in ('stop', 'update') for c in docker.calls[before:])


def test_pending_stop_cannot_produce_a_final_wal_proof(tmp_path, monkeypatch):
    root, docker, captured, args, reads = stop_fixture(tmp_path, monkeypatch)
    docker.pending = True
    with pytest.raises(host.HostActionError):
        host.fence_stop_postgres(root, captured, **args)
    assert not reads and docker.row['State']['Running']
    assert (root/'fence').read_text() == '42000000'
    assert not any(c[1] in ('kill', 'start', 'rm') for c in docker.calls)


@pytest.mark.parametrize('change', ['image', 'mount', 'process', 'resources'])
def test_configuration_drift_prevents_stop_before_native_fence_write(tmp_path, monkeypatch, change):
    root, docker, captured, args, reads = stop_fixture(tmp_path, monkeypatch)
    if change == 'image':docker.row['Image'] = 'sha256:'+'2'*64
    elif change == 'mount':docker.row['Mounts'][0]['Source'] = '/another/data'
    elif change == 'process':docker.row['State']['StartedAt'] = 'restarted'
    else:docker.row['HostConfig']['Memory'] = 1
    with pytest.raises(host.HostActionError):
        host.fence_stop_postgres(root, captured, **args)
    assert (root/'fence').read_text() == '41000003' and not reads
    assert not any(c[1] in ('update', 'stop') for c in docker.calls)


def test_effective_mount_order_is_not_configuration_drift(tmp_path, monkeypatch):
    root, docker, _, args, reads = stop_fixture(tmp_path, monkeypatch)
    docker.row['Mounts'].append({'Type': 'bind', 'Source': str(root/'snapshots'), 'Destination': '/snapshots', 'RW': True})
    captured = host.capture_container('a'*64, docker)
    docker.row['Mounts'].reverse()
    assert host.fence_stop_postgres(root, captured, **args)['restartDisabled']
