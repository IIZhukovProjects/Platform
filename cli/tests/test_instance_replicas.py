"""One-replica placement is isolated from workers, VPN and shared credentials."""

import base64
from copy import deepcopy
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from platform_cli import instance_remote as common
from platform_cli import instance_replicas as cli
from platform_cli import instance_host_observer, instance_mesh_relay
from platform_cli.client import ClientError
from platform_cli.instance import Topology
from platform_cli.main import parser

sys.modules.setdefault('instance_remote', common)
sys.modules.setdefault('instance_host_observer', instance_host_observer)
sys.modules.setdefault('instance_mesh_relay', instance_mesh_relay)
spec = importlib.util.spec_from_file_location('replica_remote_review', Path(common.__file__).with_name('instance_replica_remote.py'))
remote = importlib.util.module_from_spec(spec); spec.loader.exec_module(remote)

API_IMAGE, UI_IMAGE = 'sha256:' + 'a' * 64, 'sha256:' + 'b' * 64


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    installation = tmp_path / 'installation'; installation.mkdir()
    directory = installation / 'state'; directory.mkdir()
    root = tmp_path / 'rollout'; root.mkdir()
    live = tmp_path / 'live'; live.mkdir(); (live / 'lock').touch(); (live / 'fence').write_text('10')
    images = {
        API_IMAGE: {'Id': API_IMAGE, 'Size': 1024, 'Config': {'Env': ['PATH=/usr/bin'], 'Labels': {'platform.source': 'old-production'}, 'Cmd': ['python'], 'Entrypoint': None}},
        UI_IMAGE: {'Id': UI_IMAGE, 'Size': 1024, 'Config': {'Env': ['PATH=/usr/bin'], 'Labels': {'platform.source': 'old-ui'}, 'Cmd': ['nginx'], 'Entrypoint': ['/docker-entrypoint.sh'], 'StopSignal': 'SIGQUIT'}},
    }
    environment = {'PATH': '/usr/bin', 'DATABASE_URL': 'postgresql://qa:qa@10.77.0.5:28000/platform',
        'PLATFORM_ENCRYPTION_KEY': 'qa-shared-key', 'PLATFORM_CONTROL_TOKEN': 'qa-control-token', 'PLATFORM_STATE_DIR': '/state',
        'PLATFORM_CACHE_ENABLED': 'true', 'PLATFORM_CACHE_CREDENTIALS_FILE': '/state/platform-cache.json', 'PLATFORM_VPS_ID': 'vps_source'}
    capsule = {'services': {
        'api': {'image': API_IMAGE, 'environment': environment, 'network_mode': 'host', 'restart': 'unless-stopped', 'init': True,
            'command': ['uvicorn', 'platform_backend.app:create_app', '--factory', '--host', '0.0.0.0', '--port', '8000'],
            'volumes': ['/source/state:/state'], 'mem_limit': 512 * 1024**2, 'cpus': 1.0},
        'ui': {'image': UI_IMAGE, 'environment': {'PATH': '/usr/bin', 'PLATFORM_API_UPSTREAM': '10.77.0.5:8000'}, 'restart': 'unless-stopped',
            'init': True, 'ports': ['10.77.0.5:18101:80'], 'mem_limit': 128 * 1024**2, 'cpus': 0.25}},
        'files': {'platform-cache.json': {'data': base64.b64encode(b'{"password":"qa-cache"}').decode(),
            'hash': common.digest(b'{"password":"qa-cache"}'), 'mode': 0o600}},
        'canonical': {k: v for k, v in environment.items() if k != 'PATH'}, 'imageSizes': {API_IMAGE: 1024, UI_IMAGE: 1024},
        'database': {'database': 'platform', 'systemId': '1234'}}
    common.write(root / 'capsule.json', capsule)
    request = {'action': 'add', 'project': 'pd-test', 'installationRoot': str(installation), 'live': str(live),
        'source': {'id': 'vps_source', 'mesh': '10.77.0.5'}, 'target': {'id': 'vps_target', 'mesh': '10.77.0.1'},
        'apiMemory': 512 * 1024**2, 'uiMemory': 128 * 1024**2, 'apiCpu': 1.0, 'uiCpu': 0.25,
        'capsuleHash': common.digest((root / 'capsule.json').read_bytes())}
    common.write(root / 'request.json', request)
    current, events = {}, []

    def row(role, service, suffix='old'):
        image = images.get(service['image'], {'Config': {}})['Config']
        environment = dict(v.split('=', 1) for v in image.get('Env', [])); environment.update(service.get('environment', {}))
        labels = dict(image.get('Labels') or {}); labels.update(service.get('labels', {})); labels.update({'com.docker.compose.service': role})
        ports = {}
        if service.get('ports'):
            address, number = remote.port(service); ports = {'80/tcp': [{'HostIp': address, 'HostPort': str(number)}]}
        return {'Id': role + '-' + suffix, 'Image': service['image'], 'State': {'Running': True, 'StartedAt': suffix},
            'Config': {'Env': [k + '=' + v for k, v in environment.items()], 'Labels': labels,
                'Cmd': service.get('command', image.get('Cmd')), 'Entrypoint': image.get('Entrypoint'), 'StopSignal': image.get('StopSignal')},
            'HostConfig': {'NetworkMode': service.get('network_mode', 'pd-test_default'), 'PortBindings': ports,
                'Memory': service.get('mem_limit', 0), 'NanoCpus': int(service.get('cpus', 0) * 1000000000), 'Init': service.get('init'),
                'RestartPolicy': {'Name': service.get('restart', 'no'), 'MaximumRetryCount': 0}},
            'Mounts': [{'Type': 'bind', 'Source': item.split(':')[0], 'Destination': item.split(':')[1], 'RW': len(item.split(':')) < 3 or item.split(':')[2] != 'ro'} for item in service.get('volumes', [])]}

    before = {'services': {'data-infra': {'image': API_IMAGE, 'environment': {'UNRELATED': 'keep'}},
        'vpn': {'image': API_IMAGE, 'environment': {'VPN': 'untouched'}}}}
    for role, value in before['services'].items():
        current[role] = row(role, value)
    common.write(live / 'compose.json', before)
    result = SimpleNamespace(root=root, live=live, directory=directory, installation=installation, capsule=capsule,
        request=request, current=current, events=events, before=deepcopy(before), row=row, images=images,
        fail_compose=False, on_term=None)

    def command(argv, **kwargs):
        events.append(argv)
        if argv[:3] == ['docker', 'ps', '-aq']:
            return '\n'.join(current).encode()
        if argv[:2] == ['docker', 'inspect']:
            return json.dumps(list(current.values())).encode()
        if argv[:3] == ['docker', 'image', 'inspect']:
            return json.dumps([images[argv[3]]]).encode()
        if argv[:3] == ['docker', 'exec', '-i']:
            return json.dumps(capsule['database']).encode()
        if argv[0] == 'ss' or argv[0] in ('systemd-run', 'systemctl'):
            return b''
        if argv[:2] == ['docker', 'info']:
            return str(tmp_path).encode()
        if argv[:2] == ['docker', 'kill']:
            next(v for v in current.values() if v['Id'] == argv[-1])['State']['Running'] = False
            if result.on_term: result.on_term()
            return b''
        if argv[:2] == ['docker', 'rm']:
            role = next(k for k, v in current.items() if v['Id'] == argv[-1]); del current[role]
            return b''
        raise AssertionError(argv)

    def run(argv, **kwargs):
        events.append(argv)
        if result.fail_compose:
            return SimpleNamespace(returncode=1)
        services = json.loads((live / 'compose.json').read_bytes())['services']
        for role in remote.ROLES:
            current[role] = row(role, services[role], 'new-' + str(len(events)))
        return SimpleNamespace(returncode=0)

    def call(mode):
        monkeypatch.setattr(sys, 'argv', ['replica.py', str(root), mode]); remote.main()
    monkeypatch.setattr(remote.mesh_relay, 'discover', lambda *args, **kwargs: None)
    monkeypatch.setattr(common, 'command', command)
    monkeypatch.setattr(remote.subprocess, 'run', run)
    monkeypatch.setattr(common, '_ROOT_UID', os.geteuid())
    monkeypatch.setattr(remote.os, 'cpu_count', lambda: 4)
    monkeypatch.setattr(remote, 'memory_available', lambda: 4 * 1024**3)
    monkeypatch.setattr(remote, 'busy_cpu', lambda seconds=10: 0.1)
    def urlopen(*args, **kwargs):
        response = BytesIO(b'ok'); response.status = 200; return response
    monkeypatch.setattr(remote.urllib.request, 'urlopen', urlopen)
    result.call = call
    return result


def test_add_rebases_identity_and_preserves_workers_and_shared_secrets(runtime):
    protected = deepcopy(runtime.current)
    runtime.call('prepare'); runtime.call('apply'); runtime.call('confirm')
    assert {r: v for r, v in runtime.current.items() if r not in remote.ROLES} == protected
    api = dict(v.split('=', 1) for v in runtime.current['api']['Config']['Env'])
    assert api['PLATFORM_VPS_ID'] == 'vps_target'
    assert api['DATABASE_URL'] == runtime.capsule['services']['api']['environment']['DATABASE_URL']
    assert api['PLATFORM_ENCRYPTION_KEY'] == 'qa-shared-key'
    assert (runtime.directory / 'platform-cache.json').read_bytes() == b'{"password":"qa-cache"}'
    assert runtime.current['ui']['HostConfig']['PortBindings']['80/tcp'][0]['HostIp'] == '10.77.0.1'
    assert json.loads((runtime.root / 'state.json').read_bytes())['state'] == 'committed'


def test_add_rollback_removes_only_owned_replica(runtime):
    before = deepcopy(runtime.current)
    runtime.call('prepare'); runtime.call('apply'); runtime.call('rollback')
    assert runtime.current == before
    assert json.loads((runtime.live / 'compose.json').read_bytes()) == runtime.before


def test_remove_and_rollback_preserve_images_and_other_roles(runtime):
    runtime.call('prepare'); runtime.call('apply'); runtime.call('confirm')
    old_images = {r: runtime.current[r]['Image'] for r in remote.ROLES}
    root = runtime.root / 'remove'; root.mkdir()
    request = {**runtime.request, 'action': 'remove'}
    common.write(root / 'request.json', request); common.write(root / 'capsule.json', runtime.capsule)
    runtime.root = root
    def call(mode):
        sys.argv = ['replica.py', str(root), mode]; remote.main()
    protected = {r: deepcopy(v) for r, v in runtime.current.items() if r not in remote.ROLES}
    call('prepare'); call('apply')
    assert not set(remote.ROLES) & set(runtime.current)
    call('rollback')
    assert {r: runtime.current[r]['Image'] for r in remote.ROLES} == old_images
    assert {r: v for r, v in runtime.current.items() if r not in remote.ROLES} == protected


@pytest.mark.parametrize('damage', ['existing-api', 'capsule', 'conflicting-file'])
def test_add_preflight_refuses_before_mutation(runtime, damage):
    if damage == 'existing-api':
        runtime.current['api'] = runtime.row('api', runtime.capsule['services']['api'])
    elif damage == 'capsule':
        (runtime.root / 'capsule.json').write_text('{}')
    else:
        file = runtime.directory / 'platform-cache.json'; file.write_text('other-secret'); file.chmod(0o600)
    original = (runtime.live / 'compose.json').read_bytes()
    with pytest.raises(AssertionError): runtime.call('prepare')
    assert (runtime.live / 'compose.json').read_bytes() == original
    assert not any(e[:2] == ['docker', 'kill'] for e in runtime.events)


def test_foreign_protected_container_blocks_apply(runtime):
    runtime.call('prepare'); runtime.current['vpn']['Id'] = 'another-vpn'
    with pytest.raises(AssertionError, match='Unselected'): runtime.call('apply')
    assert not any(e[:2] == ['docker', 'kill'] for e in runtime.events)


def test_foreign_replica_blocks_rollback(runtime):
    runtime.call('prepare'); runtime.call('apply')
    runtime.current['api']['Id'] = 'foreign-api'
    with pytest.raises(AssertionError, match='ownership'): runtime.call('rollback')
    assert runtime.current['api']['Id'] == 'foreign-api'


def test_operator_cli_scope_and_parser():
    args = parser().parse_args(['instance', 'replica', 'add', 'prod', '192.0.2.2', '--from', '192.0.2.1'])
    assert args.action == 'replica' and args.replica_action == 'add' and args.source == '192.0.2.1'
    topology = Topology('prod', ['192.0.2.1', '192.0.2.2'], ['192.0.2.1'], ['192.0.2.1'], [], '192.0.2.1', '192.0.2.1')
    assert cli.placement(args, topology) == ('192.0.2.1', '192.0.2.2')
    args.replica_action = 'remove'; args.address = args.source
    with pytest.raises(ClientError): cli.placement(args, topology)


def test_ingress_changes_only_target_after_health_and_keeps_other_routes():
    pool = {'spec': {'routes': [{'id': 'other'}], 'backends': [
        {'id': 'platform-ui', 'replicas': [{'id': 'old', 'vpsId': 'source', 'port': 18101}]},
        {'id': 'other', 'replicas': [{'id': 'app', 'vpsId': 'target', 'port': 9999}]}]}}
    changed = cli.ingress_spec(pool, 'target', 18101, enabled=True)
    assert changed['backends'][1] == pool['spec']['backends'][1]
    assert changed['routes'] == pool['spec']['routes']
    drained = cli.ingress_spec({'spec': changed}, 'target', 18101, enabled=False)
    assert drained['backends'][0]['replicas'][-1]['state'] == 'draining'
    with pytest.raises(ClientError):
        cli.ingress_spec(pool, 'source', 18101, enabled=False)


def test_refs_are_explicit_private_files_and_no_state_directory_copy(runtime):
    (runtime.directory / 'ignored.db').write_text('must-not-copy')
    file = runtime.directory / 'platform-cache.json'; file.write_text('cache'); file.chmod(0o600)
    result = remote.copy_files(runtime.capsule['services']['api']['environment'], runtime.directory)
    assert set(result) == {'platform-cache.json'}
    file.unlink(); file.symlink_to(runtime.directory / 'ignored.db')
    with pytest.raises(AssertionError, match='symlink'):
        remote.copy_files(runtime.capsule['services']['api']['environment'], runtime.directory)


def test_source_capture_exports_only_approved_files_and_immutable_images(runtime):
    compose = {'services': deepcopy(runtime.capsule['services'])}
    compose['services']['api']['volumes'] = [str(runtime.directory) + ':/state']
    for role, value in compose['services'].items():
        runtime.current[role] = runtime.row(role, value)
    # Source may also contain workers: capture never copies or changes them.
    for role in ('data-infra', 'vpn'):
        compose['services'][role] = runtime.before['services'][role]
    common.write(runtime.live / 'compose.json', compose)
    file = runtime.directory / 'platform-cache.json'; file.write_text('private-cache-config'); file.chmod(0o600)
    (runtime.installation / 'config.env').write_text(''.join(k + '=' + v + '\n' for k, v in runtime.capsule['canonical'].items()))
    (runtime.installation / 'config.env').chmod(0o600)
    (runtime.directory / 'old.sqlite').write_text('must-not-copy')
    before = deepcopy(runtime.current)
    runtime.call('capture'); runtime.call('check-source')
    exported = json.loads((runtime.root / 'export.json').read_bytes())
    assert set(exported['services']) == set(remote.ROLES)
    assert set(exported['files']) == {'platform-cache.json'}
    assert {r: v['image'] for r, v in exported['services'].items()} == {'api': API_IMAGE, 'ui': UI_IMAGE}
    assert runtime.current == before
    assert not any(e[:2] in (['docker', 'kill'], ['docker', 'rm']) for e in runtime.events)
    runtime.current['api']['Id'] = 'another-source'
    with pytest.raises(AssertionError, match='Source runtime changed'):
        runtime.call('check-source')


@pytest.mark.parametrize('damage', ['candidate', 'fence', 'request', 'memory', 'cpu', 'occupied-port'])
def test_admission_or_plan_drift_never_starts_a_replica(runtime, monkeypatch, damage):
    if damage == 'memory': monkeypatch.setattr(remote, 'memory_available', lambda: 10)
    if damage == 'cpu': monkeypatch.setattr(remote.os, 'cpu_count', lambda: 1)
    if damage == 'occupied-port':
        command = common.command
        monkeypatch.setattr(common, 'command', lambda argv, **kwargs: b'LISTEN' if argv[0] == 'ss' else command(argv, **kwargs))
    if damage in ('memory', 'cpu', 'occupied-port'):
        mode = 'prepare'
    else:
        runtime.call('prepare'); mode = 'apply'
        if damage == 'candidate': (runtime.root / 'candidate.json').write_text('{}')
        elif damage == 'fence': (runtime.live / 'fence').write_text('999999999')
        else: (runtime.root / 'request.json').write_text('{}')
    with pytest.raises((AssertionError, KeyError)): runtime.call(mode)
    assert not set(remote.ROLES) & set(runtime.current)
    assert not any(e[:2] == ['docker', 'compose'] for e in runtime.events)


def test_partial_compose_failure_does_not_claim_foreign_container(runtime, monkeypatch):
    runtime.call('prepare')
    def failed(argv, **kwargs):
        spec = json.loads((runtime.live / 'compose.json').read_bytes())['services']['api']
        runtime.current['api'] = runtime.row('api', spec, 'unknown')
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr(remote.subprocess, 'run', failed)
    with pytest.raises(AssertionError, match='Compose failed'): runtime.call('apply')
    with pytest.raises(AssertionError, match='ownership'): runtime.call('rollback')
    assert runtime.current['api']['Id'] == 'api-unknown'


def test_foreign_replacement_during_remove_drain_is_never_recreated(runtime, monkeypatch):
    runtime.call('prepare'); runtime.call('apply'); runtime.call('confirm')
    root = runtime.root / 'remove'; root.mkdir()
    common.write(root / 'request.json', {**runtime.request, 'action': 'remove'})
    common.write(root / 'capsule.json', runtime.capsule)
    monkeypatch.setattr(sys, 'argv', ['helper.py', str(root), 'prepare']); remote.main()
    def replace(): runtime.current['api']['Id'] = 'foreign-running-api'
    runtime.on_term = replace
    monkeypatch.setattr(sys, 'argv', ['helper.py', str(root), 'apply'])
    with pytest.raises(AssertionError, match='changed while draining'): remote.main()
    assert runtime.current['api']['Id'] == 'foreign-running-api'


def test_traffic_intent_precedes_put_and_concurrent_restore_is_refused():
    events = []
    pool = {'id': 'pool', 'revision': 1, 'spec': {'name': 'Platform ingress', 'backends': [
        {'id': 'platform-ui', 'replicas': [{'id': 'source', 'vpsId': 'source', 'port': 18101}]}]}}
    class API:
        def request(self, method, path, body=None):
            events.append(method)
            if path == '/traffic/pools': return [pool]
            if method == 'PUT': raise OSError('lost response')
            return {**pool, 'spec': {'concurrent': 'change'}}
    with pytest.raises(OSError):
        cli.traffic(API(), 'target', 18101, enabled=True, record=lambda value: events.append('durable-intent'))
    assert events.index('durable-intent') < events.index('PUT')
    with pytest.raises(ClientError, match='concurrently'):
        cli.restore_traffic(API(), {'id': 'pool', 'before': pool['spec'], 'after': {}})


@pytest.mark.parametrize('jump', ['', '192.0.2.95'])
def test_cli_add_uses_healthy_source_without_hub_and_commits_profile_only_after_confirm(tmp_path, runtime, monkeypatch, jump):
    source, target, hub = '192.0.2.1', '192.0.2.2', '192.0.2.95'
    topology = Topology('prod', [source, target, hub], [hub], [source], [], source, source)
    topology.jump = jump
    state = {'replicas': [source], 'commit': 'old-production', 'databaseStorage': {'vpn': 'preserve'}, 'hostsState': {
        source: runtime.request['source'], target: runtime.request['target'], hub: {'id': 'hub', 'mesh': '10.77.0.95'}}}
    state['pins'] = {hub: 'pinned-existing-jump'}
    events, uploaded = [], []
    environment = runtime.capsule['services']['api']['environment']
    class Node:
        def command(self, *argv, **kwargs):
            events.append(argv[-1])
            if argv[-1] == 'preflight': return json.dumps({'missingImages': [API_IMAGE, UI_IMAGE], 'requiredDisk': 2 * 1024**3})
            return '{"state":"committed"}' if argv[-1] == 'confirm' else '{}'
        def put(self, value, path): uploaded.append(path)
        def read(self, path):
            assert path.endswith('/export.json')
            return json.dumps(runtime.capsule).encode()
        @contextmanager
        def forward(self, *args): yield 12345
    class Profile:
        data = {'hosts': {source: {}, target: {}}, 'configuration': {'PLATFORM_ENCRYPTION_KEY': 'qa-shared-key', 'PLATFORM_CONTROL_TOKEN': 'qa-control-token'}}
        def configuration(self): return dict(self.data['configuration'])
        def save(self):
            events.append('profile-save')
            assert 'confirm' in events
        @contextmanager
        def connect(self, addresses, **kwargs):
            assert addresses == [source, target] and hub not in addresses
            assert kwargs == {'pins': state['pins'], 'jump': jump}
            yield {source: Node(), target: Node()}
    helper = tmp_path / 'helper'; helper.write_text('committed QA helper')
    monkeypatch.setattr(cli, 'helpers', lambda *args: ('a'*40, {'rollout.py': helper, 'instance_remote.py': helper}))
    monkeypatch.setattr(cli, 'transfer_image', lambda *args, **kwargs: events.append('transfer-immutable-image'))
    monkeypatch.setattr(cli, 'schedule', lambda *args: {'operationId': 'audited-operation', 'mode': 'api'})
    monkeypatch.setattr(cli, 'wait_applied', lambda *args: events.append('healthy'))
    args = SimpleNamespace(source=source, address=target, replica_action='add', config_dir=tmp_path, commit='HEAD',
        api_memory=512*1024**2, ui_memory=128*1024**2, api_cpus=1.0, ui_cpus=0.25)
    profile = Profile()
    receipt = cli.run(args, topology, state, profile, tmp_path)
    assert receipt['state'] == 'committed' and receipt['audit']['mode'] == 'api' and not receipt['codeUpdated']
    assert state['replicas'] == [source, target] and state['worker_hosts'] == [source] and state['builder_host'] == source
    assert state['commit'] == 'old-production' and state['databaseStorage'] == {'vpn': 'preserve'}
    assert profile.data['configuration'] == runtime.capsule['canonical']
    assert events.index('healthy') < events.index('confirm') < events.index('profile-save')
    assert not any(path.endswith('config.env') for path in uploaded)


def retired(runtime, *, replace=True):
    runtime.current.clear()
    before = deepcopy(runtime.before)
    before['services'].update(deepcopy(runtime.capsule['services']))
    common.write(runtime.live / 'compose.json', before)
    runtime.request.update(adoptRetiredRuntime=True, replaceRetiredConfiguration=replace)
    common.write(runtime.root / 'request.json', runtime.request)
    return (runtime.live / 'compose.json').read_bytes()


def test_retired_adoption_archives_definitions_and_rollback_never_restarts_retired_workers(runtime):
    original = retired(runtime)
    config = runtime.installation / 'config.env'; config.write_text('# old bytes\nDATABASE_URL=old-retired\n'); config.chmod(0o600)
    credential = runtime.directory / 'platform-cache.json'; credential.write_text('old-private-cache'); credential.chmod(0o600)
    runtime.call('prepare')
    assert (runtime.root / 'original.json').read_bytes() == original
    assert set(json.loads((runtime.root / 'candidate.json').read_bytes())['services']) == {'api', 'ui'}
    runtime.call('apply')
    assert set(runtime.current) == {'api', 'ui'}
    assert common.configuration_values(config.read_bytes())['PLATFORM_VPS_ID'] == 'vps_target'
    runtime.call('rollback')
    assert not runtime.current and (runtime.live / 'compose.json').read_bytes() == original
    assert config.read_bytes() == b'# old bytes\nDATABASE_URL=old-retired\n'
    assert credential.read_bytes() == b'old-private-cache'


@pytest.mark.parametrize('damage', ['not-explicit', 'existing-project-container', 'foreign-state-mount', 'unapproved-file-replacement'])
def test_retired_adoption_refuses_unsafe_or_implicit_takeover(runtime, monkeypatch, damage):
    retired(runtime)
    if damage == 'not-explicit':
        runtime.request['adoptRetiredRuntime'] = False; runtime.request['replaceRetiredConfiguration'] = False
        common.write(runtime.root / 'request.json', runtime.request)
    elif damage == 'existing-project-container':
        runtime.current['vpn'] = runtime.row('vpn', runtime.before['services']['vpn'])
        runtime.current['vpn']['State']['Running'] = False
    elif damage == 'foreign-state-mount':
        command = common.command
        def foreign(argv, **kwargs):
            if argv == ['docker', 'ps', '-aq', '--no-trunc']: return b'foreign-global-container'
            if argv == ['docker', 'inspect', 'foreign-global-container']:
                return json.dumps([{'Mounts': [{'Source': str(runtime.directory)}]}]).encode()
            return command(argv, **kwargs)
        monkeypatch.setattr(common, 'command', foreign)
    else:
        runtime.request['replaceRetiredConfiguration'] = False
        common.write(runtime.root / 'request.json', runtime.request)
        file = runtime.directory / 'platform-cache.json'; file.write_text('another-config'); file.chmod(0o600)
    before = (runtime.live / 'compose.json').read_bytes()
    with pytest.raises(AssertionError): runtime.call('prepare')
    assert (runtime.live / 'compose.json').read_bytes() == before and not (runtime.root / 'plan.json').exists()
    assert not any(e[:2] == ['docker', 'kill'] for e in runtime.events)


def test_existing_exact_images_skip_transfer_and_preflight_disk_checks_operational_reserve(runtime, monkeypatch, capsys):
    reservations = []
    monkeypatch.setattr(remote, 'disk_check', lambda root, required: reservations.append(required))
    runtime.call('preflight')
    admission = json.loads(capsys.readouterr().out)
    assert admission == {'missingImages': [], 'requiredDisk': 2 * 1024**3}
    assert reservations == [2 * 1024**3]
    assert not (runtime.root / 'plan.json').exists()


def test_disk_failure_is_before_staging_or_runtime_changes(runtime, monkeypatch):
    def reject(root, required): raise AssertionError('Insufficient image staging disk')
    monkeypatch.setattr(remote, 'disk_check', reject)
    with pytest.raises(AssertionError, match='disk'): runtime.call('preflight')
    assert not (runtime.root / 'plan.json').exists()
    assert set(runtime.current) == {'vpn', 'data-infra'}
    assert not any('save' in e or 'load' in e or e[:2] == ['docker', 'kill'] for e in runtime.events)


def test_cpu_observation_covers_ten_seconds_and_checks_busy_budget(runtime, monkeypatch):
    monkeypatch.setattr(remote, 'busy_cpu', lambda seconds=10: 0.6)
    with pytest.raises(AssertionError, match='60 percent'): runtime.call('prepare')
    assert not (runtime.root / 'plan.json').exists()


def test_canonical_configuration_cas_blocks_confirmation_and_unknown_rollback(runtime):
    runtime.call('prepare'); runtime.call('apply')
    config = runtime.installation / 'config.env'
    config.write_text(config.read_text() + 'PLATFORM_OPERATOR_EDIT=preserve\n')
    with pytest.raises(AssertionError, match='Canonical'): runtime.call('confirm')
    with pytest.raises(AssertionError, match='outside'): runtime.call('rollback')
    assert 'PLATFORM_OPERATOR_EDIT=preserve' in config.read_text()


@pytest.mark.parametrize('canonical', [
    'postgresql://qa:qa@/platform?host=10.77.0.4&port=28000&target_session_attrs=read-write',
    'postgresql://qa:qa@/platform?host=10.77.0.4,10.77.0.5&port=28010&target_session_attrs=read-write',
    'postgresql://qa:qa@/platform?host=10.77.0.4,10.77.0.5&port=28010,28010&target_session_attrs=read-write',
])
def test_database_endpoint_difference_preserves_nonendpoint_bytes_and_supports_libpq_lists(canonical):
    actual = 'postgresql://qa:qa@/platform?host=10.77.0.5&port=28600&target_session_attrs=read-write'
    assert remote.database_template(actual) == remote.database_template(canonical)


@pytest.mark.parametrize('bad', [
    'postgresql://qa:other@/platform?host=10.77.0.4&port=28000',
    'postgresql://qa:qa@/other?host=10.77.0.4&port=28000',
    'postgresql://qa:qa@/platform?host=10.77.0.4&port=28000&connect_timeout=100',
    'postgresql://qa:qa@/platform?host=10.77.0.4,8.8.8.8&port=28000',
    'postgresql://qa:qa@/platform?host=10.77.0.4,10.77.0.4&port=28000',
    'postgresql://qa:qa@/platform?host=10.77.0.4,10.77.0.5&port=28000,28010,28020',
    'postgresql://qa:qa@/platform?host=10.77.0.4&port=28000&host=10.77.0.5',
    'postgresql://qa:qa@/platform?host=10.77.0.4&port=28000&servicefile=/external',
])
def test_canonical_database_change_cannot_change_credentials_database_options_or_ambiguous_endpoints(bad):
    actual = 'postgresql://qa:qa@/platform?host=10.77.0.5&port=28600'
    try:
        equivalent = remote.database_template(actual) == remote.database_template(bad)
    except (AssertionError, ValueError):
        equivalent = False
    assert not equivalent


def test_source_capture_exports_canonical_database_but_retains_actual_runtime_snapshot(runtime, monkeypatch):
    canonical = 'postgresql://qa:qa@/platform?host=10.77.0.4&port=28000&target_session_attrs=read-write'
    actual = 'postgresql://qa:qa@/platform?host=10.77.0.5&port=28600&target_session_attrs=read-write'
    compose = {'services': deepcopy(runtime.capsule['services'])}
    compose['services']['api']['environment']['DATABASE_URL'] = actual
    compose['services']['api']['volumes'] = [str(runtime.directory) + ':/state']
    for role, value in compose['services'].items(): runtime.current[role] = runtime.row(role, value)
    for role in ('data-infra', 'vpn'): compose['services'][role] = runtime.before['services'][role]
    common.write(runtime.live / 'compose.json', compose)
    config = {**runtime.capsule['canonical'], 'DATABASE_URL': canonical}
    path = runtime.installation / 'config.env'; path.write_text(''.join(k+'='+v+'\n' for k,v in config.items())); path.chmod(0o600)
    path = runtime.directory / 'platform-cache.json'; path.write_text('private-cache-config'); path.chmod(0o600)
    before = remote.snapshot({r: runtime.current[r] for r in remote.ROLES})
    command, probes = common.command, []
    def checked(argv, **kwargs):
        if argv[:3] == ['docker', 'exec', '-i']:
            probes.append(json.loads(kwargs['stdin'])['canonicalDatabaseUrl'])
        return command(argv, **kwargs)
    monkeypatch.setattr(common, 'command', checked)
    runtime.call('capture'); runtime.call('check-source')
    exported = json.loads((runtime.root/'export.json').read_bytes())
    assert exported['services']['api']['environment']['DATABASE_URL'] == canonical
    assert exported['canonical']['DATABASE_URL'] == canonical
    assert exported['source'] == before == remote.snapshot({r: runtime.current[r] for r in remote.ROLES})
    assert dict(v.split('=',1) for v in runtime.current['api']['Config']['Env'])['DATABASE_URL'] == actual
    assert probes == [canonical, canonical]


@pytest.mark.parametrize('selected', [None, 'refs/heads/feature'])
def test_replica_helpers_fetch_default_main_or_missing_explicit_ref_without_touching_checkout(tmp_path, selected):
    import subprocess
    origin, repository = tmp_path/'origin', tmp_path/'checkout'
    origin.mkdir()
    subprocess.run(['git','init','-b','main',str(origin)],check=True,capture_output=True)
    files=origin/'cli/src/platform_cli';files.mkdir(parents=True)
    (files/'instance_remote.py').write_text('old common helper')
    subprocess.run(['git','-C',str(origin),'add','.'],check=True,capture_output=True)
    def commit(message):
        subprocess.run(['git','-C',str(origin),'-c','user.name=QA','-c','user.email=qa@example.invalid',
            '-c','core.hooksPath=/dev/null','commit','--no-gpg-sign','-m',message],check=True,capture_output=True)
        return subprocess.check_output(['git','-C',str(origin),'rev-parse','HEAD'],text=True).strip()
    old=commit('old helper only')
    subprocess.run(['git','clone',str(origin),str(repository)],check=True,capture_output=True)
    (repository/'uncommitted.txt').write_text('local changes must stay')
    if selected:subprocess.run(['git','-C',str(origin),'switch','-c','feature'],check=True,capture_output=True)
    (files/'instance_remote.py').write_text('new common helper')
    (files/'instance_replica_remote.py').write_text('new replica helper')
    (files/'instance_host_observer.py').write_text('committed observer proof')
    (files/'instance_mesh_relay.py').write_text('committed relay proof')
    subprocess.run(['git','-C',str(origin),'add','.'],check=True,capture_output=True)
    expected=commit('complete helper pair')
    output=tmp_path/'helpers';output.mkdir()
    sha,prepared=cli.helpers(repository,selected,output)
    assert sha==expected
    assert prepared['rollout.py'].read_text()=='new replica helper'
    assert prepared['instance_remote.py'].read_text()=='new common helper'
    assert prepared['instance_host_observer.py'].read_text()=='committed observer proof'
    assert subprocess.check_output(['git','-C',str(repository),'rev-parse','HEAD'],text=True).strip()==old
    assert (repository/'uncommitted.txt').read_text()=='local changes must stay'
    assert all(path.stat().st_mode & 0o777==0o600 for path in prepared.values())


def test_replica_helper_resolution_rejects_leading_option_before_git(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.subprocess,'run',lambda *a,**kw:pytest.fail('Git must not receive an option as a ref'))
    with pytest.raises(ClientError,match='option'):cli.helpers(tmp_path,'--upload-pack=unsafe',tmp_path)


def test_replica_helper_missing_file_has_clear_client_error(tmp_path):
    import subprocess
    repository=tmp_path/'repository';repository.mkdir()
    subprocess.run(['git','init',str(repository)],check=True,capture_output=True)
    (repository/'ordinary.txt').write_text('no helpers')
    subprocess.run(['git','-C',str(repository),'add','.'],check=True,capture_output=True)
    subprocess.run(['git','-C',str(repository),'-c','user.name=QA','-c','user.email=qa@example.invalid',
        '-c','core.hooksPath=/dev/null','commit','--no-gpg-sign','-m','QA'],check=True,capture_output=True)
    with pytest.raises(ClientError,match='both committed'):cli.helpers(repository,'HEAD',tmp_path)


def test_ui_empty_compose_volume_list_is_equivalent_to_no_mounts(runtime):
    spec = deepcopy(runtime.capsule['services']['ui'])
    spec['volumes'] = []
    row = runtime.row('ui', spec)
    remote.ui_baseline(spec, row, runtime.images[UI_IMAGE]['Config'])


@pytest.mark.parametrize('volumes', [['/tmp/unreviewed:/usr/share/nginx/html'], [{'type': 'bind', 'source': '/tmp/unreviewed', 'target': '/usr/share/nginx/html'}]])
def test_ui_explicit_mounts_still_require_separate_review(runtime, volumes):
    spec = deepcopy(runtime.capsule['services']['ui'])
    row = runtime.row('ui', spec)
    spec['volumes'] = volumes
    with pytest.raises(AssertionError, match='UI overlays require separate review'):
        remote.ui_baseline(spec, row, runtime.images[UI_IMAGE]['Config'])


@pytest.mark.parametrize('outcome', ['confirm', 'rollback'])
def test_hub_api_adopts_only_saved_relay_and_rollback_restores_it(runtime, monkeypatch, outcome):
    relay = {'id': 'd' * 64, 'fingerprint': 'f' * 64, 'configurationHash': 'c' * 64, 'started': 'old', 'running': True}
    monkeypatch.setattr(remote.mesh_relay, 'discover', lambda *args, **kwargs: deepcopy(relay))
    command = common.command
    def wrapped(args, **kwargs):
        if args[:2] == ['docker', 'stop'] and args[-1] == relay['id']:
            relay['running'] = False; runtime.events.append(args); return b''
        if args[:2] == ['docker', 'start'] and args[-1] == relay['id']:
            relay.update(running=True, started='own-restart'); runtime.events.append(args); return b''
        if args[0] == 'ss' and args[-1] == 'sport = :8000':
            return b'known private API relay' if relay['running'] else b''
        return command(args, **kwargs)
    monkeypatch.setattr(common, 'command', wrapped)
    protected = deepcopy(runtime.current)
    runtime.call('prepare')
    assert relay['running']  # Preflight never interrupts the current endpoint.
    runtime.call('apply')
    assert not relay['running'] and set(remote.ROLES) <= set(runtime.current)
    runtime.call(outcome)
    if outcome == 'rollback':
        assert relay['running'] and runtime.current == protected
    else:
        assert not relay['running']
    stops = [item for item in runtime.events if item[:2] == ['docker', 'stop']]
    assert stops == [['docker', 'stop', '--time', '90', relay['id']]]


def test_changed_relay_is_not_stopped_or_replaced(runtime, monkeypatch):
    relay = {'id': 'd' * 64, 'fingerprint': 'f' * 64, 'configurationHash': 'c' * 64, 'started': 'old', 'running': True}
    monkeypatch.setattr(remote.mesh_relay, 'discover', lambda *args, **kwargs: deepcopy(relay))
    runtime.call('prepare'); relay['id'] = 'e' * 64
    with pytest.raises(AssertionError, match='changed concurrently'): runtime.call('apply')
    assert relay['running'] and not any(item[:2] == ['docker', 'stop'] for item in runtime.events)
