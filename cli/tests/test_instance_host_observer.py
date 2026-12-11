"""A root view is exempt only for the exact bounded host-observer contract."""

from copy import deepcopy
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from platform_cli import instance_host_observer as observer
from platform_cli import instance_replicas as cli
from platform_cli.client import private_write
from platform_cli.instance import Topology
from .test_instance_replicas import common, remote, retired, runtime


@pytest.fixture
def collector(tmp_path, monkeypatch):
    agent = tmp_path / 'agent'; agent.mkdir(mode=0o700)
    data = agent / 'data-runtime'; data.mkdir(mode=0o700)
    base = data / 'instances'; base.mkdir(mode=0o700)
    monkeypatch.setattr(observer, 'AGENT_ROOT', agent)
    monkeypatch.setattr(observer, 'RUNTIME_ROOT', base)
    project = 'pd-obs-mon-host-' + 'a' * 24
    root = base / project[3:]; root.mkdir(mode=0o700)
    path = root / 'collector.json'
    config = {'receivers': {'hostmetrics': {'root_path': '/hostfs'}, 'journald': {'root_path': '/hostfs', 'journalctl_path': '/usr/bin/journalctl'},
        'filelog/docker': {'include': ['/hostfs/var/lib/docker/containers/*/*-json.log']}}}
    path.write_text(json.dumps(config)); path.chmod(0o600)
    image = {'Id': observer.IMAGE, 'Config': {'Entrypoint': ['/otelcol-contrib'], 'Cmd': ['--config=upstream-default.yaml']}}
    row = {'Id': 'c' * 64, 'Image': observer.IMAGE, 'State': {'Pid': 12345, 'Running': True, 'StartedAt': '2100-01-01T00:00:00.000000000Z'}, 'Config': {'Entrypoint': ['/otelcol-contrib'],
        'Cmd': ['--config=/etc/otelcol/platform.yaml'], 'Labels': {'com.docker.compose.project': project,
            'com.docker.compose.service': 'metrics', 'com.docker.compose.project.working_dir': str(root),
            'com.docker.compose.project.config_files': str(root / 'compose.json')}}, 'HostConfig': {'ReadonlyRootfs': True},
        'Mounts': [dict(observer.ROOT_VIEW), {'Type': 'bind', 'Source': str(path),
            'Destination': '/etc/otelcol/platform.yaml', 'RW': False}]}
    result = SimpleNamespace(row=row, image=image, config=config, root=root, path=path, mounted=path)
    original = observer.os.open
    def opened(value, *args, **kwargs):
        return original(result.mounted if str(value) == '/proc/12345/root/etc/otelcol/platform.yaml' else value, *args, **kwargs)
    monkeypatch.setattr(observer.os, 'open', opened)
    return result


def image_command(collector):
    def command(argv):
        if argv == ['docker', 'inspect', collector.row['Id']]: return json.dumps([collector.row]).encode()
        assert argv == ['docker', 'image', 'inspect', observer.IMAGE]
        return json.dumps([collector.image]).encode()
    return command


def test_exact_pinned_host_observer_returns_only_hashes(collector, tmp_path):
    result = observer.proof(collector.row, [tmp_path / 'installation/state'], image_command(collector), owner=os.geteuid())
    assert set(result) == {'container', 'image', 'configuration', 'file'}
    assert '/hostfs' not in json.dumps(result) and 'collector.json' not in json.dumps(result)


def test_mount_iteration_order_is_not_observer_drift_but_mount_values_are(collector):
    original = observer.proof(collector.row, [], image_command(collector), owner=os.geteuid())
    def command(argv):
        if argv == ['docker', 'inspect', collector.row['Id']]:
            row = deepcopy(collector.row); row['Mounts'].reverse()
            return json.dumps([row]).encode()
        return image_command(collector)(argv)
    assert observer.proof(collector.row, [], command, owner=os.geteuid()) == original
    collector.row['Mounts'].reverse()
    assert observer.proof(collector.row, [], command, owner=os.geteuid()) == original
    collector.row['Mounts'][0]['RW'] = True
    with pytest.raises(AssertionError): observer.proof(collector.row, [], command, owner=os.geteuid())


@pytest.mark.parametrize('role,queue', [('metrics', 'volume-metrics'), ('host-collector', 'volume-host-collector')])
def test_queue_bind_is_pinned_to_exact_renderer_role(collector, role, queue):
    if role == 'host-collector':
        project = 'pd-obs_' + 'b' * 32 + '-primary'
        previous = collector.root; collector.root = previous.parent / project[3:]; previous.rename(collector.root)
        collector.path = collector.root / 'collector.json'; collector.mounted = collector.path
        collector.row['Config']['Labels'].update({'com.docker.compose.project': project, 'com.docker.compose.service': role,
            'com.docker.compose.project.working_dir': str(collector.root), 'com.docker.compose.project.config_files': str(collector.root / 'compose.json')})
        collector.row['Mounts'][1]['Source'] = str(collector.path)
    mount = {'Type': 'bind', 'Source': str(collector.root / queue), 'Destination': '/queue', 'RW': True}
    collector.row['Mounts'].append(mount)
    assert observer.proof(collector.row, [], image_command(collector), owner=os.geteuid())
    mount['RW'] = False
    with pytest.raises(AssertionError, match='queue'): observer.proof(collector.row, [], image_command(collector), owner=os.geteuid())
    mount['RW'] = True; mount['Source'] = str(collector.root / 'other-volume')
    with pytest.raises(AssertionError, match='queue'): observer.proof(collector.row, [], image_command(collector), owner=os.geteuid())


@pytest.mark.parametrize('bad', [None, 'parent', 'owner', 'gid', 'rw'])
def test_native_uid999_config_requires_root_private_chain_and_readonly_mount(collector, tmp_path, monkeypatch, bad):
    stat = observer.os.fstat
    inode = collector.path.stat().st_ino
    def native(fd):
        info = stat(fd)
        if info.st_ino == inode:
            return SimpleNamespace(**{key: getattr(info, key) for key in ('st_mode', 'st_nlink', 'st_size', 'st_ino', 'st_dev', 'st_mtime_ns', 'st_ctime_ns')},
                st_uid=998 if bad == 'owner' else 999, st_gid=998 if bad == 'gid' else 999)
        return info
    monkeypatch.setattr(observer.os, 'fstat', native)
    if bad == 'parent': collector.root.parent.chmod(0o755)
    if bad == 'rw': collector.row['Mounts'][1]['RW'] = True
    if bad:
        with pytest.raises(AssertionError): observer.proof(collector.row, [], image_command(collector), owner=os.geteuid())
    else:
        assert observer.proof(collector.row, [], image_command(collector), owner=os.geteuid())['file'][2] == 999


@pytest.mark.parametrize('receivers', [{}, {'docker_stats': {'endpoint': 'unix:///var/run/docker.sock'}},
    {'nop/drain': {}}, {'prometheus/log-forwarder': {'config': {'scrape_configs': [{'job_name': 'log', 'static_configs': [{'targets': ['127.0.0.1:19466']}]}]}}}])
def test_absent_optional_receivers_are_safe(collector, receivers):
    collector.config['receivers'] = receivers
    collector.path.write_text(json.dumps(collector.config))
    assert observer.proof(collector.row, [], image_command(collector), owner=os.geteuid())


@pytest.mark.parametrize('receivers', [{'filelog/custom': {'include': ['/*/**']}},
    {'journald': {'root_path': '/hostfs', 'journalctl_path': '/bin/sh'}},
    {'prometheus/log-forwarder': {'config': {'scrape_configs': [{'file_sd_configs': [{'files': ['/*/**']}]}]}}},
    {'prometheus/log-forwarder': {'config': {'scrape_configs': [{'static_configs': [{'targets': ['localhost:1']}], 'bearer_token_file': '/anything'}]}}}])
def test_unknown_file_consumers_or_discovery_are_rejected(collector, receivers):
    collector.config['receivers'] = receivers
    collector.path.write_text(json.dumps(collector.config))
    with pytest.raises(AssertionError): observer.proof(collector.row, [], image_command(collector), owner=os.geteuid())


def test_unknown_remote_config_extension_is_rejected_even_without_literal_hostfs(collector):
    collector.config['extensions'] = {'opamp': {'server': {'ws': {'endpoint': 'wss://remote.invalid'}}}}
    collector.path.write_text(json.dumps(collector.config))
    with pytest.raises(AssertionError, match='extension'):
        observer.proof(collector.row, [], image_command(collector), owner=os.geteuid())


def test_fifo_config_is_rejected_without_waiting_for_a_writer(collector):
    import time
    collector.path.unlink()
    os.mkfifo(collector.path, 0o600)
    started = time.monotonic()
    with pytest.raises(AssertionError, match='owned/private'):
        observer.proof(collector.row, [], image_command(collector), owner=os.geteuid())
    assert time.monotonic() - started < 1


@pytest.mark.parametrize('bad', ['old-bind', 'ctime-after-start', 'pid-reused', 'binary-overlay', 'environment'])
def test_effective_mount_process_and_executable_proofs_are_required(collector, bad):
    command = image_command(collector)
    if bad == 'old-bind':
        collector.mounted = collector.path.with_suffix('.previous')
        collector.path.rename(collector.mounted)
        collector.path.write_text(json.dumps(collector.config)); collector.path.chmod(0o600)
    elif bad == 'ctime-after-start': collector.row['State']['StartedAt'] = '2000-01-01T00:00:00.000000000Z'
    elif bad == 'binary-overlay': collector.row['Mounts'].append({'Source': '/unknown', 'Destination': '/otelcol-contrib'})
    elif bad == 'environment': collector.row['Config']['Env'] = ['LD_PRELOAD=/hostfs/unsafe.so']
    elif bad == 'pid-reused':
        def command(argv):
            if argv[1] == 'image': return image_command(collector)(argv)
            current = deepcopy(collector.row); current['State']['Pid'] += 1
            return json.dumps([current]).encode()
    with pytest.raises(AssertionError): observer.proof(collector.row, [], command, owner=os.geteuid())


@pytest.mark.parametrize('damage', ['image', 'command', 'entrypoint', 'role', 'project', 'root-rw', 'propagation',
    'mount', 'config-rw', 'symlink', 'mode', 'runtime-mode', 'provider', 'receiver', 'another-hostfs', 'protected',
    'duplicate-json', 'oversized'])
def test_unknown_or_file_reading_observer_is_rejected(collector, tmp_path, damage):
    row = collector.row
    if damage == 'image': row['Image'] = 'sha256:' + 'd' * 64
    elif damage == 'command': row['Config']['Cmd'].append('--config=/hostfs/credentials')
    elif damage == 'entrypoint': row['Config']['Entrypoint'] = ['/bin/sh']
    elif damage == 'role': row['Config']['Labels']['com.docker.compose.service'] = 'api'
    elif damage == 'project': row['Config']['Labels']['com.docker.compose.project'] = 'pd-unowned'
    elif damage == 'root-rw': row['Mounts'][0]['RW'] = True
    elif damage == 'propagation': row['Mounts'][0]['Propagation'] = 'rshared'
    elif damage == 'mount': row['Mounts'][1]['Source'] = '/elsewhere/collector.json'
    elif damage == 'config-rw': row['Mounts'][1]['RW'] = True
    elif damage == 'symlink':
        old = collector.path.with_suffix('.actual'); collector.path.rename(old); collector.path.symlink_to(old)
    elif damage == 'mode': collector.path.chmod(0o644)
    elif damage == 'runtime-mode': collector.root.chmod(0o755)
    elif damage == 'provider': collector.config['exporters'] = {'otlp': {'headers': '${file:/secrets}'}}
    elif damage == 'receiver': collector.config['receivers']['filelog/docker']['include'] = ['/hostfs/opt/platform-installation/config.env']
    elif damage == 'another-hostfs': collector.config['receivers']['filelog/x'] = {'include': ['/hostfs/etc/passwd']}
    elif damage == 'protected': collector.config['exporters'] = {'otlp': {'path': str(tmp_path / 'installation/state')}}
    elif damage == 'duplicate-json': collector.path.write_text('{"receivers":{},"receivers":{}}')
    elif damage == 'oversized': collector.path.write_bytes(b' ' * (1024**2 + 1))
    if damage in ('provider', 'receiver', 'another-hostfs', 'protected'):
        collector.path.write_text(json.dumps(collector.config))
    with pytest.raises((AssertionError, KeyError)):
        observer.proof(row, [tmp_path / 'installation/state'], image_command(collector), owner=os.geteuid())


def install_collector(runtime, collector, monkeypatch):
    original = common.command
    extra = []
    def command(argv, **kwargs):
        if argv == ['docker', 'ps', '-aq', '--no-trunc']: return b'observer'
        if argv == ['docker', 'inspect', 'observer']: return json.dumps([collector.row, *extra]).encode()
        if argv == ['docker', 'inspect', collector.row['Id']]: return json.dumps([collector.row]).encode()
        if argv == ['docker', 'image', 'inspect', observer.IMAGE]: return json.dumps([collector.image]).encode()
        return original(argv, **kwargs)
    monkeypatch.setattr(common, 'command', command)
    return extra


def test_retired_empty_runtime_accepts_only_proven_observer_and_rechecks_at_write(runtime, collector, monkeypatch):
    retired(runtime)
    install_collector(runtime, collector, monkeypatch)
    runtime.call('prepare')
    plan = json.loads((runtime.root / 'plan.json').read_bytes())
    assert set(plan['observers']) == {collector.row['Id']}
    collector.row['Mounts'].reverse()  # Docker map iteration order is not drift.
    runtime.call('apply')
    assert (runtime.directory / 'platform-cache.json').exists()
    runtime.call('rollback')
    assert not runtime.current and not (runtime.directory / 'platform-cache.json').exists()


@pytest.mark.parametrize('damage', ['config', 'image', 'mount', 'direct-readonly-credential'])
def test_observer_drift_or_any_direct_credential_consumer_blocks_write(runtime, collector, monkeypatch, damage):
    retired(runtime)
    extra = install_collector(runtime, collector, monkeypatch)
    runtime.call('prepare')
    if damage == 'config':
        # Even another harmless config is a concurrent change, not ours to claim.
        collector.config['service'] = {'telemetry': {'logs': {'level': 'warn'}}}
        collector.path.write_text(json.dumps(collector.config))
    elif damage == 'image': collector.row['Image'] = 'sha256:' + 'e' * 64
    elif damage == 'mount': collector.row['Mounts'][0]['RW'] = True
    else: extra.append({'Mounts': [{'Source': str(runtime.directory / 'platform-cache.json'), 'RW': False}]})
    with pytest.raises(AssertionError): runtime.call('apply')
    assert not (runtime.directory / 'platform-cache.json').exists()
    assert not runtime.current


def test_observer_change_after_initial_guard_before_file_write_is_refused(runtime, collector, monkeypatch):
    retired(runtime)
    install_collector(runtime, collector, monkeypatch)
    target = runtime.directory / 'platform-cache.json'
    target.write_bytes(b'old-credentials'); target.chmod(0o600)
    runtime.call('prepare')
    original = common.closed_file
    def changed(path, *args):
        value = original(path, *args)
        if path == target:
            collector.config['service'] = {'telemetry': {'logs': {'level': 'warn'}}}
            collector.path.write_text(json.dumps(collector.config))
        return value
    monkeypatch.setattr(common, 'closed_file', changed)
    with pytest.raises(AssertionError, match='observer changed'):
        runtime.call('apply')
    assert target.read_bytes() == b'old-credentials'


@pytest.mark.parametrize('jump', ['', '192.0.2.95'])
def test_replica_resume_forwards_only_configured_pinned_jump(runtime, tmp_path, monkeypatch, jump):
    source, target = '192.0.2.1', '192.0.2.2'
    topology = Topology('prod', [source, target, '192.0.2.95'], [source], [source], [], source, source, jump=jump)
    state = {'pins': {'192.0.2.95': 'existing-pinned-key'}, 'hostsState': {target: runtime.request['target']}}
    raw = json.dumps(runtime.capsule).encode()
    history = tmp_path / 'rollouts/prod/run.json'
    private_write(history, json.dumps({'id': 'run', 'kind': 'replica-placement', 'requesting': True,
        'sourceAddress': source, 'targetAddress': target, 'root': '/qa', 'action': 'add', 'capsuleHash': common.digest(raw)}))
    from contextlib import contextmanager
    class Node:
        def read(self, path): return raw
        def command(self, *args): return '{"state":"committed"}'
        @contextmanager
        def forward(self, *args): yield 12345
    class Profile:
        data = {}
        def configuration(self): return runtime.capsule['services']['api']['environment']
        def save(self): pass
        @contextmanager
        def connect(self, addresses, **kwargs):
            assert addresses == [source, target] and kwargs == {'pins': state['pins'], 'jump': jump}
            yield {source: Node(), target: Node()}
    monkeypatch.setattr(cli, 'wait_applied', lambda *args: None)
    assert cli.resume(SimpleNamespace(rollout='run', config_dir=tmp_path), topology, state, Profile())['state'] == 'committed'
