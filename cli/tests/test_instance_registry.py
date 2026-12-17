"""Worker-only registry files stay inside the existing state bind and fence."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
import stat
import time
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from platform_cli import instance_remote as remote, instance_update as update
from platform_cli.instance_access import AccessProfile
from platform_cli.client import ClientError
from .test_instance_cache import runtime


@pytest.fixture(scope='module')
def ca():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Isolated registry QA')])
    now = datetime.now(timezone.utc)
    return (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(123).not_valid_before(now-timedelta(days=1)).not_valid_after(now+timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM))


@pytest.fixture
def registry(runtime, monkeypatch, ca):
    state = runtime.credentials.parent
    state.chmod(0o700)
    # Synthetic pytest roots live below world-writable /tmp. Test the real
    # ancestor guard separately; the capsule still checks its private state dir.
    def private_test_state(path):
        assert path == state and path.stat().st_mode & 0o777 == 0o700
    monkeypatch.setattr(remote, 'registry_parent_guard', private_test_state)
    before = json.loads(runtime.before)
    spec = {'image': 'vps-old', 'network_mode': 'host', 'environment': {'UNCHANGED': 'original'},
            'command': ['serve'], 'volumes': [str(state)+':/state'], 'labels': {'platform.source': 'b'*40}}
    before['services']['vps'] = spec
    worker = deepcopy(runtime.rows['api'])
    worker.update(Id='vps-old', Image='vps-old-image')
    worker['Config'].update(Env=['UNCHANGED=original'], Labels={
        'com.docker.compose.service': 'vps', 'platform.source': 'b'*40})
    runtime.rows['vps'] = worker
    runtime.before = json.dumps(before).encode(); (runtime.live/'compose.json').write_bytes(runtime.before)
    runtime.request.pop('cacheEnabled')
    runtime.request['images'] = {'vps': 'vps-new'}
    credentials = b'{"username":"qa-user","password":"qa-secret-not-production"}'
    manifest = dict(server='10.77.0.5:5443', credentialsHash=remote.digest(credentials), caHash=remote.digest(ca))
    runtime.request['registryPull'] = manifest
    (runtime.root/'request.json').write_text(json.dumps(runtime.request))
    for kind, raw in (('credentials', credentials), ('ca', ca)):
        remote.write(runtime.root/('registry-input-'+kind), raw)
    command = remote.command
    def wrapped(argv, **kwargs):
        if argv[:3] == ['docker', 'image', 'inspect'] and argv[3] == 'vps-old-image':
            return json.dumps([{'Id': argv[3], 'Config': {'Env': [], 'Labels': spec['labels'],
                'Cmd': ['serve'], 'Entrypoint': None}}]).encode()
        if argv[:2] == ['docker', 'run'] and 'registry-pull-settings-v1' in argv[-1]:
            return b'registry-pull-settings-v1\n'
        return command(argv, **kwargs)
    monkeypatch.setattr(remote, 'command', wrapped)
    runtime.registry_credentials = credentials
    runtime.registry_manifest = manifest
    return runtime


def test_registry_apply_changes_only_worker_env_files_and_image(registry, capsys):
    protected = {k: deepcopy(v) for k, v in registry.rows.items() if k != 'vps'}
    registry.call('prepare')
    assert not (registry.credentials.parent/'registry-pull.json').exists()
    plan = json.loads((registry.root/'plan.json').read_text())
    assert 'qa-secret-not-production' not in json.dumps(plan)+capsys.readouterr().out
    registry.call('apply'); registry.call('confirm')
    current = json.loads((registry.live/'compose.json').read_text())['services']['vps']
    assert current['environment'] == remote.registry_environment({'UNCHANGED': 'original'}, '10.77.0.5:5443')
    assert current['volumes'] == json.loads(registry.before)['services']['vps']['volumes']
    assert registry.canonical.read_bytes() == registry.original_config
    assert protected == {k: v for k, v in registry.rows.items() if k != 'vps'}
    for item in plan['registryFiles'].values():
        assert os.stat(item['path']).st_mode & 0o777 == 0o600


def test_rollback_restores_absence_and_old_ref_only_after_owned_drain(registry):
    registry.call('prepare')
    registry.call('apply')

    def draining():
        assert (registry.credentials.parent/'registry-pull.json').read_bytes() == registry.registry_credentials

    registry.on_term = draining
    registry.call('rollback')
    assert ['docker', 'kill', '--signal=TERM', 'vps-new'] in registry.events
    assert not (registry.credentials.parent/'registry-pull.json').exists()
    assert not (registry.credentials.parent/'registry-ca.crt').exists()
    assert dict(v.split('=', 1) for v in registry.rows['vps']['Config']['Env']) == {'UNCHANGED': 'original'}
    assert registry.rows['vps']['Image'] == 'vps-old-image'
    assert registry.canonical.read_bytes() == registry.original_config


def test_prior_referenced_files_and_modes_are_restored_exactly(registry, ca):
    state = registry.credentials.parent
    old = b'{"username":"old","password":"old-qa-only"}'
    for name, raw, mode in (('registry-pull.json', old, 0o400), ('registry-ca.crt', ca, 0o644)):
        (state/name).write_bytes(raw); (state/name).chmod(mode)
    compose = json.loads(registry.before)
    env = remote.registry_environment({'UNCHANGED': 'original'}, '10.77.0.8:5443')
    compose['services']['vps']['environment'] = env
    registry.rows['vps']['Config']['Env'] = [key+'='+value for key, value in env.items()]
    registry.before = json.dumps(compose).encode(); (registry.live/'compose.json').write_bytes(registry.before)
    registry.call('prepare'); registry.call('apply'); registry.call('rollback')
    assert (state/'registry-pull.json').read_bytes() == old
    assert (state/'registry-pull.json').stat().st_mode & 0o777 == 0o400
    assert (state/'registry-ca.crt').stat().st_mode & 0o777 == 0o644
    assert dict(v.split('=', 1) for v in registry.rows['vps']['Config']['Env']) == env


def test_candidate_proves_new_image_defaults_plus_preserved_explicit_environment(registry, monkeypatch):
    registry.rows['vps']['Config']['Env'].append('PYTHON_VERSION=3.12.12')
    registry.image_environment = ['PYTHON_VERSION=3.12.13']
    command = remote.command
    def old_image(argv, **kwargs):
        if argv[:4] == ['docker', 'image', 'inspect', 'vps-old-image']:
            result = json.loads(command(argv, **kwargs))
            result[0]['Config']['Env'] = ['PYTHON_VERSION=3.12.12']
            return json.dumps(result).encode()
        return command(argv, **kwargs)
    monkeypatch.setattr(remote, 'command', old_image)
    registry.call('prepare'); registry.call('apply'); registry.call('confirm')
    actual = dict(item.split('=', 1) for item in registry.rows['vps']['Config']['Env'])
    assert actual['PYTHON_VERSION'] == '3.12.13'
    assert actual['UNCHANGED'] == 'original'
    assert actual['PLATFORM_DELIVERY_PULL_CREDENTIAL_FILE'] == '/state/registry-pull.json'


@pytest.mark.parametrize('drift', ['stage', 'target', 'worker', 'mount'])
def test_prepare_or_apply_refuses_unknown_artifacts_before_term(registry, drift):
    if drift == 'mount':
        registry.rows['vps']['Mounts'][0]['Source'] += '-foreign'
        with pytest.raises(AssertionError, match='mount'): registry.call('prepare')
    else:
        registry.call('prepare')
        if drift == 'stage': (registry.root/'registry-input-ca').write_bytes(b'changed')
        elif drift == 'target':
            target = registry.credentials.parent/'registry-pull.json'; target.write_bytes(b'foreign'); target.chmod(0o600)
        else: registry.rows['vps']['Id'] = 'foreign'
        with pytest.raises(AssertionError): registry.call('apply')
    assert not any(e[:2] == ['docker', 'kill'] for e in registry.events)
    assert registry.canonical.read_bytes() == registry.original_config


def test_post_drain_file_cas_never_overwrites_a_concurrent_operator(registry):
    registry.call('prepare')
    target = registry.credentials.parent/'registry-pull.json'
    def changed(): target.write_bytes(b'foreign-after-drain'); target.chmod(0o600)
    registry.on_term = changed
    with pytest.raises(AssertionError, match='concurrently'): registry.call('apply')
    assert target.read_bytes() == b'foreign-after-drain'
    assert not (registry.credentials.parent/'registry-ca.crt').exists()


def test_local_profile_is_file_ref_only_and_never_changes_global_configuration(tmp_path, ca):
    profile = AccessProfile(tmp_path, 'qa')
    credential = tmp_path/'pull.json'; credential.write_bytes(b'{"username":"qa","password":"not-production"}'); credential.chmod(0o600)
    certificate = tmp_path/'ca.crt'; certificate.write_bytes(ca); certificate.chmod(0o644)
    profile.data['configuration'] = {'API': 'unchanged'}
    profile.data['registryPull'] = dict(registry='10.77.0.5:5443', credentialsFile=str(credential), caFile=str(certificate))
    manifest, data = update.registry_profile(profile)
    assert set(manifest) == {'server', 'credentialsHash', 'caHash'}
    assert data['credentials'] == credential.read_bytes()
    assert profile.configuration() == {'API': 'unchanged'}
    os.link(credential, tmp_path/'extra-link')
    with pytest.raises(ClientError, match='local profile'): update.registry_profile(profile)


@pytest.mark.parametrize('kind', ['fifo', 'symlink', 'mode', 'size'])
def test_file_guards_refuse_before_unbounded_read(tmp_path, kind):
    path = tmp_path/'private'
    if kind == 'fifo': os.mkfifo(path)
    elif kind == 'symlink': path.symlink_to(tmp_path/'other')
    else: path.write_bytes(b'0'*200 if kind == 'size' else b'q'); path.chmod(0o644 if kind == 'mode' else 0o600)
    started = time.monotonic()
    with pytest.raises((AssertionError, OSError)):
        remote.registry_file(path, private=True, owner={os.geteuid()}, limit=100)
    assert time.monotonic()-started < 1


def test_ca_must_never_contain_private_key_material(ca):
    secret = b'-----BEGIN PRIVATE KEY-----\nQA-only\n-----END PRIVATE KEY-----\n'
    with pytest.raises(ValueError, match='public CA'):
        remote.registry_material(b'{"username":"qa","password":"qa"}', ca+secret)


@pytest.mark.parametrize('bad', [None, 'state-public', 'parent-writable', 'parent-owner', 'symlink'])
def test_state_directory_and_all_ancestors_are_proven_closed(bad, monkeypatch):
    monkeypatch.setattr(remote, '_ROOT_UID', 0)
    class Directory:
        def __init__(self, mode, owner=0): self.mode, self.owner = mode, owner; self.parents = ()
        def resolve(self): return self
        def lstat(self): return SimpleNamespace(st_mode=self.mode, st_uid=self.owner)
    state = Directory(stat.S_IFDIR | 0o700)
    parent = Directory(stat.S_IFDIR | 0o755)
    state.parents = (parent,)
    if bad == 'state-public': state.mode = stat.S_IFDIR | 0o755
    elif bad == 'parent-writable': parent.mode = stat.S_IFDIR | 0o777
    elif bad == 'parent-owner': parent.owner = 1234
    elif bad == 'symlink': parent.mode = stat.S_IFLNK | 0o777
    if bad:
        with pytest.raises(AssertionError): remote.registry_parent_guard(state)
    else: remote.registry_parent_guard(state)


@pytest.mark.parametrize('previous', [None, ''])
def test_scope_only_signature_proves_absent_empty_and_scoped_rollouts(registry, previous):
    registry.request.pop('registryPull')
    registry.request['observabilityReconcileVpsIds'] = [] if previous is None else ['vps_'+'1'*32]
    (registry.root/'request.json').write_text(json.dumps(registry.request))
    if previous is not None:
        compose = json.loads(registry.before)
        compose['services']['vps']['environment']['PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS'] = previous
        registry.rows['vps']['Config']['Env'].append('PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS='+previous)
        (registry.live/'compose.json').write_text(json.dumps(compose))
    # Scope-image probe puts its script before the final JSON values argument.
    from unittest.mock import patch
    with patch.object(remote, 'verify_observability_scope_image'):
        registry.call('prepare')
    registry.call('apply'); registry.call('confirm')
    actual = dict(item.split('=', 1) for item in registry.rows['vps']['Config']['Env'])
    assert actual['PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS'] == ('' if previous is None else 'vps_'+'1'*32)
    assert registry.canonical.read_bytes() == registry.original_config
    assert not (registry.credentials.parent/'registry-pull.json').exists()


def test_registry_flag_parser_and_early_role_host_guards(tmp_path, monkeypatch):
    from platform_cli.main import parser
    parsed = parser().parse_args(['instance', 'redeploy', 'qa', '--component', 'vps', '--configure-registry-pull'])
    assert parsed.configure_registry_pull
    monkeypatch.setattr(update, 'registry_profile', lambda _: (_ for _ in ()).throw(AssertionError('Do not read secrets before guards')))
    for role, addresses in (('api', ['a']), ('vps', ['a', 'b'])):
        args = SimpleNamespace(component=role, on=addresses, configure_registry_pull=True,
            configuration_only=False, recovery=False, remove_source_overrides=False,
            sync_database_endpoint=False, cache_enabled=None, build_locally=False)
        topology = SimpleNamespace(hosts=['a', 'b'])
        with pytest.raises(ClientError): update.redeploy(args, topology, {}, None, 'a'*40, None)


@pytest.mark.parametrize('superseded', [False, True])
def test_profile_metadata_only_follows_current_remote_confirmation(tmp_path, superseded):
    profile = AccessProfile(tmp_path, 'qa')
    profile.data['configuration'] = {'API': 'unchanged'}
    profile.data['registryPull'] = {'registry': '10.77.0.5:5443', 'credentialsFile': 'local-only', 'caFile': 'local-only-ca'}
    before = deepcopy(profile.data)
    receipt = {'hosts': {'a': {'status': {'state': 'committed'}, 'root': '/private/rollout'}},
               'component': 'vps', 'source': 'c'*40, 'registryPull': {'server': '10.77.0.5:5443', 'credentialsHash': 'a'*64, 'caHash': 'b'*64}}
    events = []
    def command(*args):
        events.append('confirm')
        if superseded: raise AssertionError('Superseded rollout')
        return '{"state":"committed"}'
    profile.save = lambda: events.append('profile-save')
    nodes = {'a': SimpleNamespace(command=command)}
    if superseded:
        with pytest.raises(AssertionError, match='Superseded'): update.finish(nodes, receipt, lambda: None, {}, profile)
        assert profile.data == before and events == ['confirm']
    else:
        update.finish(nodes, receipt, lambda: None, {}, profile)
        assert profile.configuration() == {'API': 'unchanged'}
        assert profile.data['registryPull']['applied'] == receipt['registryPull']
        assert events == ['confirm', 'profile-save']


def test_uncertain_registry_replacement_keeps_prepared_files_until_outcome_is_proven(registry, monkeypatch):
    registry.call('prepare')
    attempts = []
    tick = [0]

    def lost_connection(argv, **kwargs):
        attempts.append(argv)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(remote.subprocess, 'run', lost_connection)
    monkeypatch.setattr(remote.time, 'monotonic', lambda: tick[0])
    monkeypatch.setattr(remote.time, 'sleep', lambda seconds: tick.__setitem__(0, tick[0] + seconds))
    with pytest.raises(RuntimeError, match='outcome is unresolved'):
        registry.call('apply')
    registry.call('auto-rollback')
    assert len(attempts) == 1
    assert (registry.credentials.parent/'registry-pull.json').read_bytes() == registry.registry_credentials
    assert registry.rows['vps']['Image'] == 'vps-old-image'
    assert json.loads((registry.root/'state.json').read_text())['state'] == 'needs_attention'
