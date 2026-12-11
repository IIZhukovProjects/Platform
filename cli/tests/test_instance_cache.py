"""API cache configuration participates in the audited rollout and rollback."""

import copy
import json
import os
import subprocess
import sys
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from platform_cli import instance_remote as remote
from platform_cli import instance_update as update
from platform_cli.client import ClientError
from platform_cli.instance_access import AccessProfile
from platform_cli.main import parser


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    installation = tmp_path / 'installation'
    installation.mkdir()
    state = installation / 'state'
    state.mkdir()
    credentials = state / 'platform-cache.json'
    credentials.write_text('{"password":"qa-only-private-password"}')
    credentials.chmod(0o600)
    canonical = installation / 'config.env'
    original_config = (b'# preserved comment\nAUTH=qa-only-token\n'
                       b'DATABASE_URL=postgresql://qa:qa@canonical:28000/platform\n')
    canonical.write_bytes(original_config)
    canonical.chmod(0o600)
    root = tmp_path / 'rollout'
    root.mkdir()
    live = tmp_path / 'live'
    live.mkdir()
    (live / 'lock').touch()
    (live / 'fence').write_text('10')
    api_environment = dict(AUTH='qa-only-token',
                           DATABASE_URL='postgresql://qa:qa@api:28600/platform')
    compose = {'services': {
        'api': {'image': 'api-old', 'environment': api_environment,
                'volumes': [str(state) + ':/state']},
        'ui': {'image': 'ui-old', 'environment': {'UPSTREAM': 'api'}},
        'data-infra': {'image': 'worker-old', 'environment': {'DATABASE_URL': 'unchanged-worker-url'}},
    }}
    before = json.dumps(compose).encode()
    (live / 'compose.json').write_bytes(before)
    (live / 'bundle.hash').write_text('old')
    request = dict(live=str(live), project='pd-test', source='a' * 40,
                   images={'api': 'api-new'}, removeOverrides=False, uiUrl='',
                   cacheEnabled=True, installationRoot=str(installation))
    (root / 'request.json').write_text(json.dumps(request))
    events = []

    def row(role):
        spec = compose['services'][role]
        return {'Id': role + '-old', 'Image': spec['image'] + '-image',
                'State': {'Running': True, 'StartedAt': 'old'},
                'Config': {'Env': [k + '=' + v for k, v in spec['environment'].items()],
                           'Cmd': ['serve'], 'Entrypoint': None,
                           'Labels': {'com.docker.compose.service': role}},
                'HostConfig': {'NetworkMode': 'host', 'PortBindings': {}, 'Memory': 0, 'NanoCpus': 0},
                'Mounts': [{'Type': 'bind', 'Source': str(state), 'Destination': '/state', 'RW': True}]
                if role == 'api' else []}

    rows = {role: row(role) for role in compose['services']}
    result = SimpleNamespace(root=root, live=live, canonical=canonical, credentials=credentials,
                             request=request, rows=rows, events=events, before=before,
                             original_config=original_config, fail_candidate=False,
                             on_term=None, probe_identity={'database': 'platform', 'systemId': '7708026981054193700'},
                             probe_failure=False)

    def command(argv, timeout=120, stdin=None):
        events.append(argv)
        if argv[:3] == ['docker', 'ps', '-aq']:
            return '\n'.join(rows).encode()
        if argv[:2] == ['docker', 'inspect']:
            if argv[2:] == list(rows):
                return json.dumps(list(rows.values())).encode()
            return json.dumps([v for v in rows.values() if v['Id'] == argv[2]]).encode()
        if argv[:3] == ['docker', 'image', 'inspect']:
            return json.dumps([{'Id': argv[3] + '-image', 'Config': {'Labels': {'platform.source': 'a' * 40}}}]).encode()
        if argv[:3] == ['docker', 'exec', '-i']:
            assert stdin and 'canonicalDatabaseUrl' in json.loads(stdin)
            assert not any('qa:qa' in item for item in argv)
            if result.probe_failure:
                raise ValueError('Database identity verification failed')
            return json.dumps(result.probe_identity).encode()
        if argv[:2] == ['docker', 'kill']:
            selected = next(row for row in rows.values() if row['Id'] == argv[-1])
            selected['State']['Running'] = False
            if result.on_term:
                result.on_term()
            return b''
        if argv[0] in ('systemd-run', 'systemctl'):
            return b''
        raise AssertionError(argv)

    def run(argv, **kwargs):
        assert argv[:2] == ['docker', 'compose']
        role = argv[-1]
        spec = json.loads((live / 'compose.json').read_text())['services'][role]
        is_new = spec['image'].endswith(('-new', '-new-image'))
        if result.fail_candidate and is_new:
            return SimpleNamespace(returncode=1)
        rows[role]['Id'] = role + ('-new' if is_new else '-restored')
        rows[role]['Image'] = spec['image'] if spec['image'].endswith('-image') else spec['image'] + '-image'
        rows[role]['State']['Running'] = True
        rows[role]['Config']['Env'] = [k + '=' + v for k, v in spec['environment'].items()]
        rows[role]['Config']['Labels']['platform.source'] = 'a' * 40
        return SimpleNamespace(returncode=0)

    def urlopen(*args, **kwargs):
        response = BytesIO(b'ready')
        response.status = 200
        return response

    def call(mode):
        monkeypatch.setattr(sys, 'argv', ['rollout', str(root), mode])
        remote.main()

    monkeypatch.setattr(remote, '_ROOT_UID', os.geteuid())
    monkeypatch.setattr(remote, 'command', command)
    monkeypatch.setattr(remote.subprocess, 'run', run)
    monkeypatch.setattr(remote.urllib.request, 'urlopen', urlopen)
    result.call = call
    return result


def test_cache_apply_preserves_all_other_environment_workers_and_config_bytes(runtime, capsys):
    protected = {k: copy.deepcopy(v) for k, v in runtime.rows.items() if k != 'api'}
    runtime.call('prepare')
    prepared = capsys.readouterr().out
    assert 'qa-only-token' not in prepared and 'qa-only-private-password' not in prepared
    assert runtime.canonical.read_bytes() == runtime.original_config
    runtime.call('apply')
    current = json.loads((runtime.live / 'compose.json').read_text())
    env = current['services']['api']['environment']
    assert env['DATABASE_URL'] == 'postgresql://qa:qa@api:28600/platform'
    assert env['PLATFORM_CACHE_ENABLED'] == 'true'
    assert env['PLATFORM_CACHE_CREDENTIALS_FILE'] == '/state/platform-cache.json'
    assert runtime.canonical.read_bytes().startswith(runtime.original_config)
    assert remote.configuration_values(runtime.canonical.read_bytes())['DATABASE_URL'] == 'postgresql://qa:qa@canonical:28000/platform'
    assert protected == {k: v for k, v in runtime.rows.items() if k != 'api'}
    runtime.call('confirm')
    assert json.loads((runtime.root / 'state.json').read_text())['state'] == 'committed'


@pytest.mark.parametrize('failed_apply', [False, True])
def test_rollback_restores_both_files_and_protected_workers(runtime, failed_apply):
    before_workers = copy.deepcopy(runtime.rows['data-infra'])
    runtime.call('prepare')
    runtime.fail_candidate = failed_apply
    if failed_apply:
        with pytest.raises(AssertionError, match='Compose failed'):
            runtime.call('apply')
    else:
        runtime.call('apply')
        runtime.call('rollback')
    previous = json.loads(runtime.before)
    previous['services']['api']['image'] = 'api-old-image'
    assert json.loads((runtime.live / 'compose.json').read_text()) == previous
    assert runtime.canonical.read_bytes() == runtime.original_config
    assert runtime.rows['api']['Image'] == 'api-old-image'
    assert runtime.rows['data-infra'] == before_workers
    assert json.loads((runtime.root / 'state.json').read_text())['state'] == 'rolled-back'


def test_config_drift_before_apply_stops_before_kill(runtime):
    runtime.call('prepare')
    runtime.canonical.write_bytes(runtime.original_config + b'UNRELATED=fresh\n')
    with pytest.raises(AssertionError, match='Canonical configuration changed'):
        runtime.call('apply')
    assert not any(argv[0] == 'systemd-run' or argv[:2] == ['docker', 'kill'] for argv in runtime.events)


def test_config_drift_blocks_rollback_without_overwriting(runtime):
    runtime.call('prepare')
    runtime.call('apply')
    changed = runtime.canonical.read_bytes() + b'UNRELATED=fresh\n'
    runtime.canonical.write_bytes(changed)
    with pytest.raises(AssertionError, match='Canonical configuration changed'):
        runtime.call('rollback')
    assert runtime.canonical.read_bytes() == changed
    assert runtime.rows['api']['Image'] == 'api-new-image'


def test_config_edit_during_drain_is_never_overwritten(runtime):
    runtime.call('prepare')
    changed = runtime.original_config + b'UNRELATED=changed-during-drain\n'
    runtime.on_term = lambda: runtime.canonical.write_bytes(changed)
    with pytest.raises(AssertionError, match='Canonical configuration changed'):
        runtime.call('apply')
    assert runtime.canonical.read_bytes() == changed
    assert (runtime.live / 'compose.json').read_bytes() == runtime.before
    assert (runtime.live / 'fence').read_text() == '10'


def test_committed_confirmation_rejects_superseded_fence(runtime):
    runtime.call('prepare')
    runtime.call('apply')
    runtime.call('confirm')
    (runtime.live / 'fence').write_text('999999999')
    with pytest.raises(AssertionError, match='Superseded rollout'):
        runtime.call('confirm')


@pytest.mark.parametrize('damage', ['permissions', 'symlink', 'wrong-mount', 'owner'])
def test_unsafe_credentials_rejected_during_prepare(runtime, monkeypatch, damage):
    if damage == 'permissions':
        runtime.credentials.chmod(0o644)
    elif damage == 'symlink':
        target = runtime.credentials.with_name('other.json')
        runtime.credentials.rename(target)
        runtime.credentials.symlink_to(target)
    elif damage == 'owner':
        monkeypatch.setattr(remote, '_ROOT_UID', os.geteuid() + 1)
    else:
        runtime.rows['api']['Mounts'][0]['Source'] = '/wrong/state'
    with pytest.raises((ValueError, AssertionError, OSError)):
        runtime.call('prepare')
    assert runtime.canonical.read_bytes() == runtime.original_config
    assert not any(argv[:2] == ['docker', 'kill'] for argv in runtime.events)


def test_credentials_changed_since_prepare_stop_before_kill(runtime):
    runtime.call('prepare')
    runtime.credentials.write_text('{"password":"rotated-qa-only"}')
    with pytest.raises(AssertionError, match='Cache credential file changed'):
        runtime.call('apply')
    assert not any(argv[:2] == ['docker', 'kill'] for argv in runtime.events)


def test_foreign_worker_replacement_stops_cache_apply(runtime):
    runtime.call('prepare')
    runtime.rows['data-infra']['Id'] = 'other-worker'
    with pytest.raises(AssertionError, match='Unselected service changed'):
        runtime.call('apply')
    assert not any(argv[:2] == ['docker', 'kill'] for argv in runtime.events)


def test_disable_cache_requires_no_credentials_and_can_use_old_image(runtime):
    runtime.request['cacheEnabled'] = False
    (runtime.root / 'request.json').write_text(json.dumps(runtime.request))
    runtime.credentials.unlink()
    runtime.call('prepare')
    runtime.call('apply')
    env = json.loads((runtime.live / 'compose.json').read_text())['services']['api']['environment']
    assert env['PLATFORM_CACHE_ENABLED'] == 'false' and 'PLATFORM_CACHE_CREDENTIALS_FILE' not in env
    assert b'PLATFORM_CACHE_CREDENTIALS_FILE' not in runtime.canonical.read_bytes()
    runtime.call('confirm')


def test_cli_cache_toggle_is_explicit_and_api_only(tmp_path):
    args = parser().parse_args(['instance', 'redeploy', 'prod', '--component', 'api', '--cache-enabled', 'true'])
    assert args.cache_enabled == 'true'
    with pytest.raises(ClientError, match='requires --component api'):
        update.redeploy(SimpleNamespace(component='workers', cache_enabled='true'), None, {}, None, 'a' * 40, None)
    with pytest.raises(ValueError, match='API-only'):
        remote.candidate({'services': {}}, {'data-infra': 'image'}, 'a' * 40, cache_enabled=True)


@pytest.mark.parametrize('confirm_fails', [False, True])
def test_profile_cache_settings_only_follow_successful_confirmation(tmp_path, confirm_fails):
    profile = AccessProfile(tmp_path, 'prod')
    profile.data['configuration'] = {'AUTH': 'qa-only-token', 'DATABASE_URL': 'kept-profile-url'}
    profile.save()
    receipt = {'hosts': {'core': {'root': '/run', 'status': {'state': 'applied'}}},
               'cacheEnabled': True, 'component': 'api', 'source': 'a' * 40}

    class Node:
        def command(self, *args):
            assert profile.configuration().get('PLATFORM_CACHE_ENABLED') is None
            if confirm_fails:
                raise ClientError('confirmation failed')
            return '{"state":"committed"}'

    if confirm_fails:
        with pytest.raises(ClientError):
            update.finish({'core': Node()}, receipt, lambda: None, {}, profile)
        assert profile.configuration() == {'AUTH': 'qa-only-token', 'DATABASE_URL': 'kept-profile-url'}
    else:
        update.finish({'core': Node()}, receipt, lambda: None, {}, profile)
        assert profile.configuration()['PLATFORM_CACHE_ENABLED'] == 'true'
        assert profile.configuration()['DATABASE_URL'] == 'kept-profile-url'
        # A resumed, already confirmed journal also repairs a lost local write.
        profile.data['configuration'].pop('PLATFORM_CACHE_ENABLED')
        update.finish({'core': Node()}, receipt, lambda: None, {}, profile)
        assert AccessProfile(tmp_path, 'prod').configuration()['PLATFORM_CACHE_ENABLED'] == 'true'


def test_superseded_committed_receipt_cannot_revert_profile_or_state(tmp_path):
    profile = AccessProfile(tmp_path, 'prod')
    profile.data['configuration'] = {'PLATFORM_CACHE_ENABLED': 'false'}
    profile.save()
    receipt = {'hosts': {'core': {'root': '/run', 'status': {'state': 'committed'}}},
               'cacheEnabled': True, 'component': 'api', 'source': 'a' * 40}
    state = {'componentCommits': {'api': 'new-source'}}

    class Node:
        def command(self, *args):
            raise ClientError('Superseded rollout')

    with pytest.raises(ClientError, match='Superseded'):
        update.finish({'core': Node()}, receipt, lambda: None, state, profile)
    assert AccessProfile(tmp_path, 'prod').configuration() == {'PLATFORM_CACHE_ENABLED': 'false'}
    assert state == {'componentCommits': {'api': 'new-source'}}


def database_runtime(runtime):
    base = 'postgresql+psycopg://qa:qa@/platform?host={host}&port={port}&target_session_attrs=read-write&connect_timeout=3'
    api = base.format(host='10.77.0.5', port=28600)
    worker = base.format(host='10.77.0.1', port=28000)
    canonical = base.format(host='10.77.0.4', port=28000)
    compose = json.loads(runtime.before)
    compose['services']['api']['environment']['DATABASE_URL'] = api
    compose['services']['data-infra']['environment']['DATABASE_URL'] = worker
    runtime.before = json.dumps(compose).encode()
    (runtime.live / 'compose.json').write_bytes(runtime.before)
    for role in ('api', 'data-infra'):
        runtime.rows[role]['Config']['Env'] = [k + '=' + v for k, v in compose['services'][role]['environment'].items()]
    runtime.original_config = ('AUTH=qa-only-token\nDATABASE_URL=' + canonical + '\n').encode()
    runtime.canonical.write_bytes(runtime.original_config)
    runtime.request.pop('cacheEnabled')
    runtime.request.update(syncDatabaseEndpoint=True, images={'data-infra': 'worker-new'})
    (runtime.root / 'request.json').write_text(json.dumps(runtime.request))
    return api, worker, canonical


def test_worker_database_sync_uses_canonical_and_preserves_every_other_service(runtime, capsys):
    _, worker, canonical = database_runtime(runtime)
    protected = {k: copy.deepcopy(v) for k, v in runtime.rows.items() if k != 'data-infra'}
    runtime.call('prepare')
    assert worker not in capsys.readouterr().out
    runtime.call('apply')
    candidate = json.loads((runtime.live / 'compose.json').read_text())
    assert candidate['services']['data-infra']['environment']['DATABASE_URL'] == canonical
    assert runtime.canonical.read_bytes() == runtime.original_config
    assert protected == {k: v for k, v in runtime.rows.items() if k != 'data-infra'}
    assert len([a for a in runtime.events if a[:3] == ['docker', 'exec', '-i']]) == 2
    runtime.call('rollback')
    previous = json.loads(runtime.before)
    previous['services']['data-infra']['image'] = 'worker-old-image'
    assert json.loads((runtime.live / 'compose.json').read_text()) == previous
    assert runtime.canonical.read_bytes() == runtime.original_config


@pytest.mark.parametrize('damage', ['credential', 'database', 'options', 'identity', 'identity-after-prepare'])
def test_worker_database_reference_mismatch_stops_before_kill(runtime, damage):
    database_runtime(runtime)
    if damage == 'identity-after-prepare':
        runtime.call('prepare')
        runtime.probe_identity = {'database': 'other', 'systemId': '123'}
        mode = 'apply'
    elif damage == 'identity':
        runtime.probe_failure = True
        mode = 'prepare'
    else:
        text = runtime.canonical.read_text()
        text = text.replace('qa:qa', 'qa:other') if damage == 'credential' else (
            text.replace('/platform?', '/other?') if damage == 'database' else
            text.replace('connect_timeout=3', 'connect_timeout=4'))
        runtime.canonical.write_text(text)
        mode = 'prepare'
    with pytest.raises((ValueError, AssertionError)):
        runtime.call(mode)
    assert not any(a[:2] == ['docker', 'kill'] for a in runtime.events)
    assert (runtime.live / 'compose.json').read_bytes() == runtime.before


@pytest.mark.parametrize('component', ['vpn', 'workers', 'all', 'api', 'ui'])
def test_database_sync_rejects_vpn_and_aggregate_scopes(component):
    with pytest.raises(ClientError, match='one supported worker'):
        update.redeploy(SimpleNamespace(component=component, sync_database_endpoint=True), None, {}, None, 'a' * 40, None)


@pytest.mark.parametrize('suffix', [
    '?host=10.77.0.4&host=10.77.0.5&port=28000',
    '?host=10.77.0.4&port=28000&hostaddr=10.77.0.6',
    '?host=10.77.0.4&port=28000&service=other',
    '?%68ost=10.77.0.4&port=28000',
    '?host=10.77.0.4%2C10.77.0.5&port=28000',
])
def test_ambiguous_libpq_endpoints_are_rejected(suffix):
    with pytest.raises(ValueError):
        remote.database_endpoint('postgresql+psycopg://qa:qa@/platform' + suffix)


def test_authority_url_sync_preserves_credentials_and_options_bytes():
    base = 'postgresql+psycopg://qa:p%40ss%2Fword@{endpoint}/platform?sslmode=disable&connect_timeout=3'
    worker, api, canonical = (base.format(endpoint=value) for value in (
        '10.77.0.1:28000', '10.77.0.5:28600', '10.77.0.4:28000'))
    assert remote.sync_database_endpoint(worker, api, canonical) == canonical


def test_database_identity_probe_on_disposable_local_postgres():
    url = os.environ.get('PLATFORM_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('Set PLATFORM_TEST_POSTGRES_URL for the local read-only probe check')
    parsed = urlsplit(url)
    assert parsed.hostname in ('127.0.0.1', '::1') and not parsed.query
    result = subprocess.run([sys.executable, '-c', remote._DATABASE_PROBE],
        input=json.dumps({'canonicalDatabaseUrl': url}).encode(),
        env={**os.environ, 'DATABASE_URL': url}, capture_output=True, timeout=30)
    assert result.returncode == 0
    identity = json.loads(result.stdout)
    assert identity['database'] == parsed.path.lstrip('/')
    assert identity['systemId'].isdigit()
