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
                             original_config=original_config,
                             on_term=None, probe_identity={'database': 'platform', 'systemId': '7708026981054193700'},
                             probe_failure=False, image_environment=[], image_labels={'platform.source': 'a' * 40}, old_exists=False)

    def command(argv, timeout=120, stdin=None):
        events.append(argv)
        if argv[:3] == ['docker', 'ps', '-aq']:
            if '--no-trunc' in argv:
                return b'old-container-still-exists' if result.old_exists else b''
            return '\n'.join(rows).encode()
        if argv[:2] == ['docker', 'inspect']:
            if argv[2:] == list(rows):
                return json.dumps(list(rows.values())).encode()
            return json.dumps([v for v in rows.values() if v['Id'] == argv[2]]).encode()
        if argv[:3] == ['docker', 'image', 'inspect']:
            image_id = argv[3] if any(row['Image'] == argv[3] for row in rows.values()) else argv[3] + '-image'
            return json.dumps([{'Id': image_id, 'Config': {'Labels': result.image_labels, 'Env': result.image_environment,
                'Cmd': ['serve'], 'Entrypoint': None}}]).encode()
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
        rows[role]['Id'] = role + ('-new' if is_new else '-restored')
        rows[role]['Image'] = spec['image'] if spec['image'].endswith('-image') else spec['image'] + '-image'
        rows[role]['State']['Running'] = True
        effective = dict(item.split('=', 1) for item in result.image_environment)
        effective.update(spec['environment'])
        rows[role]['Config']['Env'] = [k + '=' + v for k, v in effective.items()]
        rows[role]['Config']['Labels'].update(spec.get('labels', {}))
        return SimpleNamespace(returncode=0)

    def urlopen(*args, **kwargs):
        response = BytesIO(b'ready')
        response.status = 200
        return response

    def call(mode, *arguments):
        monkeypatch.setattr(sys, 'argv', ['rollout', str(root), mode, *arguments])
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


def test_rollback_restores_both_files_and_protected_workers(runtime):
    before_workers = copy.deepcopy(runtime.rows['data-infra'])
    runtime.call('prepare')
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


def configuration_runtime(runtime):
    api, worker, canonical = database_runtime(runtime)
    compose = json.loads(runtime.before)
    compose['services']['data-infra']['labels'] = {'platform.source': 'old-production-source', 'owner': 'keep'}
    compose['services']['data-infra']['network_mode'] = 'host'
    runtime.before = json.dumps(compose).encode()
    (runtime.live / 'compose.json').write_bytes(runtime.before)
    runtime.rows['data-infra']['Config']['Labels'].update(compose['services']['data-infra']['labels'])
    runtime.request.update(configurationOnly=True, cliSource=runtime.request.pop('source'),
                           images={'data-infra': '@current'})
    (runtime.root / 'request.json').write_text(json.dumps(runtime.request))
    return api, worker, canonical


def test_configuration_only_pins_current_image_and_changes_only_database_url(runtime, capsys):
    _, _, canonical = configuration_runtime(runtime)
    before = json.loads(runtime.before)
    protected = {k: copy.deepcopy(v) for k, v in runtime.rows.items() if k != 'data-infra'}
    runtime.call('prepare')
    output = json.loads(capsys.readouterr().out)
    assert output['codeUpdated'] is False and output['configurationOnly'] is True
    assert output['cliSource'] == 'a' * 40 and 'source' not in output
    assert output['images']['data-infra'] == {'old': 'worker-old-image', 'new': 'worker-old-image'}
    candidate = json.loads((runtime.root / 'candidate.json').read_text())
    expected = copy.deepcopy(before)
    expected['services']['data-infra']['image'] = 'worker-old-image'
    expected['services']['data-infra']['environment']['DATABASE_URL'] = canonical
    assert candidate == expected
    runtime.call('apply'); runtime.call('confirm')
    assert runtime.rows['data-infra']['Image'] == 'worker-old-image'
    assert runtime.rows['data-infra']['Config']['Labels']['platform.source'] == 'old-production-source'
    assert protected == {k: v for k, v in runtime.rows.items() if k != 'data-infra'}
    assert runtime.canonical.read_bytes() == runtime.original_config
    assert not any('build' in argv or 'load' in argv for argv in runtime.events)
    assert next(argv for argv in runtime.events if argv[:3] == ['docker', 'image', 'inspect'])[3] == 'worker-old-image'


def test_configuration_only_rollback_preserves_image_and_old_labels(runtime):
    configuration_runtime(runtime)
    runtime.call('prepare')
    runtime.call('apply')
    runtime.call('rollback')
    expected = json.loads(runtime.before)
    expected['services']['data-infra']['image'] = 'worker-old-image'
    assert json.loads((runtime.live / 'compose.json').read_text()) == expected
    assert runtime.rows['data-infra']['Image'] == 'worker-old-image'
    assert runtime.rows['data-infra']['Config']['Labels']['platform.source'] == 'old-production-source'


def test_configuration_only_verifies_old_user_labels_and_committed_fence(runtime):
    configuration_runtime(runtime)
    runtime.call('prepare'); runtime.call('apply')
    runtime.rows['data-infra']['Config']['Labels']['owner'] = 'drifted'
    with pytest.raises(AssertionError, match='runtime changed'):
        runtime.call('confirm')
    runtime.rows['data-infra']['Config']['Labels']['owner'] = 'keep'
    runtime.call('confirm')
    (runtime.live / 'fence').write_text('999999999')
    with pytest.raises(AssertionError, match='Superseded rollout'):
        runtime.call('confirm')


@pytest.mark.parametrize('damage', ['no-sync', 'wrong-role', 'multiple-roles', 'wrong-marker', 'source-overrides'])
def test_remote_configuration_only_rejects_unsafe_scope_before_docker(runtime, damage):
    configuration_runtime(runtime)
    if damage == 'no-sync': runtime.request['syncDatabaseEndpoint'] = False
    elif damage == 'wrong-role': runtime.request['images'] = {'vpn': '@current'}
    elif damage == 'multiple-roles': runtime.request['images']['projects'] = '@current'
    elif damage == 'wrong-marker': runtime.request['images']['data-infra'] = 'new-image'
    else: runtime.request['removeOverrides'] = True
    (runtime.root / 'request.json').write_text(json.dumps(runtime.request))
    with pytest.raises(ValueError):
        runtime.call('prepare')
    assert runtime.events == []


@pytest.mark.parametrize('damage', ['no-sync', 'many-vps', 'cache', 'local-build', 'source-overrides', 'no-helper'])
def test_cli_configuration_only_rejects_unsafe_scope(tmp_path, damage):
    args = SimpleNamespace(component='data-infra', configuration_only=True,
        sync_database_endpoint=True, on=['192.0.2.1'], build_locally=False,
        cache_enabled=None, remove_source_overrides=False)
    helper = tmp_path / 'helper'; helper.write_text('committed QA helper')
    if damage == 'no-sync': args.sync_database_endpoint = False
    elif damage == 'many-vps': args.on.append('192.0.2.2')
    elif damage == 'cache': args.cache_enabled = 'true'
    elif damage == 'local-build': args.build_locally = True
    elif damage == 'source-overrides': args.remove_source_overrides = True
    else: helper = None
    with pytest.raises(ClientError):
        update.redeploy(args, None, {}, None, 'a' * 40, None, helper=helper)


def test_configuration_only_finish_does_not_claim_helper_as_deployed_code():
    receipt = {'hosts': {'core': {'root': '/run', 'status': {'state': 'committed'}}},
               'configurationOnly': True, 'codeUpdated': False, 'syncDatabaseEndpoint': True,
               'component': 'data-infra', 'cliSource': 'a' * 40}
    state = {'commit': 'production', 'componentCommits': {'data-infra': 'old-production'}}
    before = copy.deepcopy(state)
    calls = []
    class Node:
        def command(self, *args):
            calls.append(args)
            return '{"state":"committed"}'
    update.finish({'core': Node()}, receipt, lambda: None, state)
    assert calls and state == before


@pytest.mark.parametrize('kind', ['environment', 'label'])
def test_configuration_only_effective_baseline_drift_refuses_prepare(runtime, kind):
    configuration_runtime(runtime)
    if kind == 'environment':
        runtime.rows['data-infra']['Config']['Env'].append('FEATURE_SWITCH=keep-existing-value')
    else:
        runtime.rows['data-infra']['Config']['Labels']['external-user-label'] = 'keep-existing-value'
    with pytest.raises(AssertionError, match='Effective worker'):
        runtime.call('prepare')
    assert not (runtime.root / 'plan.json').exists()
    assert not any(argv[:2] == ['docker', 'kill'] for argv in runtime.events)
    assert (runtime.live / 'compose.json').read_bytes() == runtime.before


def test_configuration_only_image_environment_and_label_defaults_are_valid(runtime):
    configuration_runtime(runtime)
    runtime.image_environment = ['IMAGE_DEFAULT=kept']
    runtime.image_labels['image-default-label'] = 'kept'
    runtime.rows['data-infra']['Config']['Env'].append('IMAGE_DEFAULT=kept')
    runtime.rows['data-infra']['Config']['Labels']['image-default-label'] = 'kept'
    runtime.call('prepare')
    assert (runtime.root / 'plan.json').exists()
    runtime.call('apply'); runtime.call('confirm')
    assert 'IMAGE_DEFAULT=kept' in runtime.rows['data-infra']['Config']['Env']
    assert runtime.rows['data-infra']['Config']['Labels']['image-default-label'] == 'kept'


def foreign_worker(runtime):
    runtime.rows['data-infra']['Id'] = 'concurrently-replaced-worker'
    runtime.rows['data-infra']['Image'] = 'concurrently-replaced-image'
    runtime.rows['data-infra']['State']['Running'] = True


def test_configuration_only_foreign_worker_before_apply_is_not_rolled_back(runtime):
    configuration_runtime(runtime); runtime.call('prepare')
    foreign_worker(runtime)
    with pytest.raises(AssertionError, match='ownership changed'):
        runtime.call('apply')
    assert runtime.rows['data-infra']['Id'] == 'concurrently-replaced-worker'
    assert not (runtime.root / 'state.json').exists()
    assert not any(argv[0] == 'systemd-run' or argv[:2] == ['docker', 'kill'] for argv in runtime.events)
    assert (runtime.live / 'compose.json').read_bytes() == runtime.before


def test_configuration_only_foreign_worker_after_arm_aborts_without_compose(runtime, monkeypatch):
    configuration_runtime(runtime); runtime.call('prepare')
    original = remote.command
    def command(argv, **kwargs):
        result = original(argv, **kwargs)
        if argv[0] == 'systemd-run': foreign_worker(runtime)
        return result
    monkeypatch.setattr(remote, 'command', command)
    monkeypatch.setattr(remote.subprocess, 'run', lambda *a, **k: pytest.fail('Foreign worker must not be recreated'))
    with pytest.raises(AssertionError, match='ownership changed'):
        runtime.call('apply')
    assert json.loads((runtime.root / 'state.json').read_text())['state'] == 'aborted'
    assert runtime.rows['data-infra']['Id'] == 'concurrently-replaced-worker'
    runtime.call('rollback')
    assert not any(argv[:2] == ['docker', 'kill'] for argv in runtime.events)


def test_configuration_only_foreign_worker_during_drain_is_never_recreated(runtime, monkeypatch):
    configuration_runtime(runtime); runtime.call('prepare')
    runtime.on_term = lambda: foreign_worker(runtime)
    monkeypatch.setattr(remote.subprocess, 'run', lambda *a, **k: pytest.fail('Foreign worker must not be recreated'))
    with pytest.raises(AssertionError, match='ownership changed'):
        runtime.call('apply')
    assert runtime.rows['data-infra']['Image'] == 'concurrently-replaced-image'
    assert (runtime.live / 'compose.json').read_bytes() == runtime.before
    assert json.loads((runtime.root / 'state.json').read_text())['ownedMutation'] is True


@pytest.mark.parametrize('compose_succeeds', [False, True])
def test_configuration_only_unknown_worker_after_compose_fails_closed(runtime, monkeypatch, compose_succeeds):
    configuration_runtime(runtime); runtime.call('prepare')
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        foreign_worker(runtime)
        return SimpleNamespace(returncode=0 if compose_succeeds else 1)
    monkeypatch.setattr(remote.subprocess, 'run', run)
    with pytest.raises(AssertionError, match='ownership changed' if compose_succeeds else 'Unexpected selected service'):
        runtime.call('apply')
    assert len(calls) == 1 and runtime.rows['data-infra']['Id'] == 'concurrently-replaced-worker'
    journal = json.loads((runtime.root / 'state.json').read_text())
    assert journal['ownedMutation'] is True and not journal.get('ownedContainers')


def test_configuration_only_unknown_worker_after_owned_id_journal_is_preserved(runtime, monkeypatch):
    configuration_runtime(runtime); runtime.call('prepare')
    original = remote.write
    def write(path, value):
        original(path, value)
        if path.name == 'state.json' and isinstance(value, dict) and value.get('ownedPhase') == 'candidate':
            foreign_worker(runtime)
    monkeypatch.setattr(remote, 'write', write)
    with pytest.raises(AssertionError, match='ownership changed'):
        runtime.call('apply')
    journal = json.loads((runtime.root / 'state.json').read_text())
    assert journal['ownedContainers']['data-infra'] != runtime.rows['data-infra']['Id']
    assert runtime.rows['data-infra']['Image'] == 'concurrently-replaced-image'


@pytest.mark.parametrize('matches', [False, True])
def test_configuration_only_code_bind_must_match_before_any_drain(runtime, matches):
    configuration_runtime(runtime)
    compose = json.loads(runtime.before)
    compose['services']['data-infra']['volumes'] = ['/compose-version:/app/backend:ro']
    runtime.before = json.dumps(compose).encode()
    (runtime.live / 'compose.json').write_bytes(runtime.before)
    runtime.rows['data-infra']['Mounts'] = [{'Type': 'bind', 'Source': '/compose-version' if matches else '/running-hotfix',
        'Destination': '/app/backend', 'RW': False}]
    if matches:
        runtime.call('prepare'); runtime.call('apply'); runtime.call('confirm')
        assert runtime.rows['data-infra']['Mounts'][0]['Source'] == '/compose-version'
    else:
        with pytest.raises(AssertionError, match='mounts differ'):
            runtime.call('prepare')
        assert not (runtime.root / 'plan.json').exists()
        assert not any(a[:2] == ['docker', 'kill'] for a in runtime.events)
        assert runtime.rows['data-infra']['Mounts'][0]['Source'] == '/running-hotfix'


@pytest.mark.parametrize('field,value', [
    ('Cmd', ['different-worker']), ('Entrypoint', ['different-entrypoint']),
    ('User', '1234'), ('WorkingDir', '/different-directory'), ('StopSignal', 'SIGQUIT'),
    ('Memory', 268435456), ('NanoCpus', 500000000), ('Privileged', True),
])
def test_configuration_only_process_or_resource_drift_is_rejected_before_drain(runtime, field, value):
    configuration_runtime(runtime)
    part = 'HostConfig' if field in ('Memory', 'NanoCpus', 'Privileged') else 'Config'
    runtime.rows['data-infra'][part][field] = value
    with pytest.raises(AssertionError):
        runtime.call('prepare')
    assert not (runtime.root / 'plan.json').exists()
    assert not any(a[:2] == ['docker', 'kill'] for a in runtime.events)


def adoption_runtime(runtime):
    _, _, canonical = configuration_runtime(runtime)
    runtime.call('prepare')
    plan = json.loads((runtime.root / 'plan.json').read_text())
    fence = plan['fence'] + 1000001
    (runtime.live / 'fence').write_text(str(fence))
    (runtime.live / 'compose.json').write_bytes((runtime.root / 'candidate.json').read_bytes())
    journal = {'state': 'applying', 'fence': fence, 'ownedMutation': True}
    (runtime.root / 'state.json').write_text(json.dumps(journal))
    row = runtime.rows['data-infra']
    row['Id'] = 'b' * 64
    row['State'].update(Running=True, Status='running')
    values = dict(item.split('=', 1) for item in row['Config']['Env'])
    values['DATABASE_URL'] = canonical
    row['Config']['Env'] = [key + '=' + value for key, value in values.items()]
    return row['Id']


@pytest.mark.parametrize('damage', [
    'wrong-id', 'not-running', 'old-exists', 'environment', 'mount', 'image',
    'protected', 'fence', 'no-owned-intent', 'already-owned', 'request-hash',
    'candidate-hash', 'canonical-hash', 'paused', 'restarting', 'short-id',
])
def test_operator_adopt_requires_all_proofs_without_any_journal_mutation(runtime, monkeypatch, damage):
    identifier = adoption_runtime(runtime)
    row = runtime.rows['data-infra']
    journal = runtime.root / 'state.json'
    if damage == 'wrong-id': identifier = 'c' * 64
    elif damage == 'short-id': identifier = identifier[:12]
    elif damage == 'not-running': row['State']['Running'] = False
    elif damage == 'old-exists': runtime.old_exists = True
    elif damage == 'environment': row['Config']['Env'].append('UNRELATED_ENV=must-not-be-lost')
    elif damage == 'mount': row['Mounts'].append({'Type': 'bind', 'Source': '/unknown', 'Destination': '/state', 'RW': True})
    elif damage == 'image': row['Image'] = 'another-image'
    elif damage == 'protected': runtime.rows['api']['Id'] = 'another-api'
    elif damage == 'fence': (runtime.live / 'fence').write_text('999999999')
    elif damage == 'no-owned-intent':
        state = json.loads(journal.read_text()); state['ownedMutation'] = False; journal.write_text(json.dumps(state))
    elif damage == 'already-owned':
        state = json.loads(journal.read_text()); state['ownedContainers'] = {'data-infra': identifier}; journal.write_text(json.dumps(state))
    elif damage == 'request-hash': (runtime.root / 'request.json').write_text(json.dumps({**runtime.request, 'cliSource': 'd' * 40}))
    elif damage == 'candidate-hash': (runtime.root / 'candidate.json').write_text('{}')
    elif damage == 'canonical-hash': runtime.canonical.write_text('DATABASE_URL=changed')
    else: row['State'][{'paused': 'Paused', 'restarting': 'Restarting'}[damage]] = True
    original = journal.read_bytes()
    monkeypatch.setattr(remote.subprocess, 'run', lambda *a, **k: pytest.fail('Adopt must never run Compose'))
    runtime.events.clear()
    with pytest.raises((AssertionError, ValueError)):
        runtime.call('adopt', identifier)
    assert journal.read_bytes() == original
    assert not any(a[:2] == ['docker', 'kill'] or a[0] in ('systemd-run', 'systemctl') for a in runtime.events)


def test_operator_adopt_already_running_candidate_then_original_confirmation(runtime, monkeypatch, capsys):
    identifier = adoption_runtime(runtime)
    capsys.readouterr()
    paths = [runtime.root / name for name in ('request.json', 'plan.json', 'candidate.json')]
    before = {path: path.read_bytes() for path in paths}
    compose_before = (runtime.live / 'compose.json').read_bytes()
    containers_before = copy.deepcopy(runtime.rows)
    monkeypatch.setattr(remote.subprocess, 'run', lambda *a, **k: pytest.fail('Adopt must never run Compose'))
    runtime.events.clear()
    runtime.call('adopt', identifier)
    state = json.loads((runtime.root / 'state.json').read_text())
    assert state['state'] == 'applied' and state['ownedPhase'] == 'candidate'
    assert state['ownedContainers'] == state['containers'] == {'data-infra': identifier}
    assert state['adoptedAt'] and len(state['helperHash']) == 64
    assert runtime.rows == containers_before and (runtime.live / 'compose.json').read_bytes() == compose_before
    assert all(path.read_bytes() == value for path, value in before.items())
    assert not any(a[:2] == ['docker', 'kill'] or a[0] in ('systemd-run', 'systemctl') for a in runtime.events)
    assert any(a[:3] == ['docker', 'exec', '-i'] for a in runtime.events)
    runtime.call('confirm')
    assert json.loads((runtime.root / 'state.json').read_text())['state'] == 'committed'


def test_operator_adopt_readiness_failure_keeps_applying_proved_ownership(runtime, monkeypatch):
    identifier = adoption_runtime(runtime)
    def unavailable(*a, **k): raise OSError('QA readiness unavailable')
    monkeypatch.setattr(remote.urllib.request, 'urlopen', unavailable)
    with pytest.raises(OSError, match='QA readiness unavailable'):
        runtime.call('adopt', identifier)
    journal = json.loads((runtime.root / 'state.json').read_text())
    assert journal['state'] == 'applying' and journal['ownedContainers'] == {'data-infra': identifier}
    assert runtime.rows['data-infra']['State']['Running'] is True


def timeout_replacement(runtime, monkeypatch, *, drift=None):
    original_run = remote.subprocess.run
    role = 'api'
    old = copy.deepcopy(runtime.rows[role])
    attempts = []

    def compose(argv, **kwargs):
        attempts.append(argv)
        if len(attempts) != 1:
            return original_run(argv, **kwargs)
        original_run(argv, **kwargs)
        replacement = runtime.rows[role]
        project = runtime.request['project']
        name = f'{project}-{role}-1'
        replacement.update(Name='/' + old['Id'][:12] + '_' + name)
        replacement['Config']['Labels'].update({
            'com.docker.compose.project': project,
            'com.docker.compose.container-number': '1',
            'com.docker.compose.oneoff': 'False',
            'com.docker.compose.replace': role + '-1',
        })
        replacement['State'].update(Running=False, Status='created', StartedAt='zero')
        runtime.rows[role] = old
        runtime.rows[role + '-replacement'] = replacement
        if drift:
            drift()
        raise remote.subprocess.TimeoutExpired(argv, kwargs['timeout'])

    def converge():
        if role + '-replacement' not in runtime.rows:
            return
        replacement = runtime.rows.pop(role + '-replacement')
        replacement['Name'] = '/' + f"{runtime.request['project']}-{role}-1"
        replacement['State'].update(Running=True, Status='running', StartedAt='new')
        runtime.rows[role] = replacement

    tick = [0]
    monkeypatch.setattr(remote.time, 'monotonic', lambda: tick[0])
    monkeypatch.setattr(remote.time, 'sleep', lambda seconds: tick.__setitem__(0, tick[0] + seconds))
    monkeypatch.setattr(remote.subprocess, 'run', compose)
    return attempts, converge


def test_compose_timeout_recovers_the_already_accepted_replacement(runtime, monkeypatch):
    runtime.call('prepare')
    protected = {role: copy.deepcopy(row) for role, row in runtime.rows.items() if role != 'api'}
    attempts, converge = timeout_replacement(runtime, monkeypatch)
    tick = remote.time.sleep

    def sleep(seconds):
        tick(seconds)
        converge()

    monkeypatch.setattr(remote.time, 'sleep', sleep)
    runtime.call('apply')
    assert len(attempts) == 1
    assert {role: runtime.rows[role] for role in protected} == protected
    status = json.loads((runtime.root / 'state.json').read_text())
    assert status['state'] == 'applied' and 'pendingCompose' not in status
    runtime.call('confirm')


def test_uncertain_replacement_blocks_timer_and_allows_explicit_recovery_after_restart(runtime, monkeypatch):
    runtime.call('prepare')
    attempts, converge = timeout_replacement(runtime, monkeypatch)
    with pytest.raises(RuntimeError, match='outcome is unresolved'):
        runtime.call('apply')
    journal = runtime.root / 'state.json'
    status = json.loads(journal.read_text())
    assert status['state'] == 'needs_attention' and status['pendingCompose']['candidate']
    runtime.call('auto-rollback')
    assert len(attempts) == 1
    with pytest.raises(RuntimeError, match='outcome is unresolved'):
        runtime.call('rollback')
    assert len(attempts) == 1
    assert json.loads(journal.read_text()) == status

    converge()
    runtime.call('auto-rollback')
    assert len(attempts) == 1
    runtime.call('rollback')
    assert len(attempts) == 2
    assert json.loads(journal.read_text())['state'] == 'rolled-back'


@pytest.mark.parametrize('damage,message', [
    ('protected', 'Unselected service changed'),
    ('fence', 'Superseded rollout'),
    ('compose', 'Compose changed'),
    ('foreign', 'Unexpected selected service'),
])
def test_timeout_convergence_rejects_foreign_changes_without_compensation(runtime, monkeypatch, damage, message):
    runtime.call('prepare')

    def drift():
        if damage == 'protected':
            runtime.rows['data-infra']['State']['StartedAt'] = 'foreign'
        elif damage == 'fence':
            (runtime.live / 'fence').write_text('999999999')
        elif damage == 'compose':
            with (runtime.live / 'compose.json').open('ab') as written:
                written.write(b'\n')
        else:
            runtime.rows['api-replacement']['Name'] = '/foreign-operator-container'

    attempts, _ = timeout_replacement(runtime, monkeypatch, drift=drift)
    with pytest.raises(AssertionError, match=message):
        runtime.call('apply')
    assert len(attempts) == 1
    assert json.loads((runtime.root / 'state.json').read_text())['state'] == 'needs_attention'


def test_timed_out_rollback_can_finish_without_starting_a_second_rollback(runtime, monkeypatch):
    runtime.call('prepare')
    runtime.call('apply')
    attempts, converge = timeout_replacement(runtime, monkeypatch)
    with pytest.raises(RuntimeError, match='outcome is unresolved'):
        runtime.call('rollback')
    status = json.loads((runtime.root / 'state.json').read_text())
    assert status['state'] == 'needs_attention' and status['pendingCompose']['candidate'] is False
    converge()
    runtime.call('rollback')
    assert len(attempts) == 1
    assert json.loads((runtime.root / 'state.json').read_text())['state'] == 'rolled-back'


def test_cli_wait_records_compose_attention_without_waiting_for_timeout(monkeypatch):
    class Node:
        def read(self, path):
            return b'{"state":"needs_attention","pendingCompose":{"candidate":true}}'

    item = {'root': '/test-rollout'}
    saved = []
    monkeypatch.setattr(update.time, 'sleep', lambda *_: pytest.fail('needs_attention must stop polling'))
    with pytest.raises(ClientError, match='Compose outcome requires attention'):
        update.wait_applied(Node(), item, None, None, lambda: saved.append(copy.deepcopy(item)))
    assert saved == [item] and item['status']['state'] == 'needs_attention'


def test_nonzero_compose_can_accept_replacement_before_it_is_visible(runtime, monkeypatch):
    runtime.call('prepare')
    original_run = remote.subprocess.run
    attempts = []
    tick = [0]

    def lost_connection(argv, **kwargs):
        attempts.append((argv, kwargs))
        return SimpleNamespace(returncode=1)

    def advance(seconds):
        tick[0] += seconds
        if tick[0] == 1:
            argv, kwargs = attempts[0]
            original_run(argv, **kwargs)
            replacement = runtime.rows['api']
            project = runtime.request['project']
            replacement['Name'] = f'/{project}-api-1'
            replacement['Config']['Labels'].update({
                'com.docker.compose.project': project,
                'com.docker.compose.container-number': '1',
                'com.docker.compose.oneoff': 'False',
                'com.docker.compose.replace': 'api-1',
            })
            replacement['State'].update(Status='running', StartedAt='new')

    monkeypatch.setattr(remote.subprocess, 'run', lost_connection)
    monkeypatch.setattr(remote.time, 'monotonic', lambda: tick[0])
    monkeypatch.setattr(remote.time, 'sleep', advance)
    runtime.call('apply')
    assert len(attempts) == 1
    assert json.loads((runtime.root / 'state.json').read_text())['state'] == 'applied'


def test_nonzero_compose_with_unchanged_placement_remains_unproven(runtime, monkeypatch):
    runtime.call('prepare')
    attempts = []
    tick = [0]

    def lost_connection(argv, **kwargs):
        attempts.append(argv)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(remote.subprocess, 'run', lost_connection)
    monkeypatch.setattr(remote.time, 'monotonic', lambda: tick[0])
    monkeypatch.setattr(remote.time, 'sleep', lambda seconds: tick.__setitem__(0, tick[0] + seconds))
    with pytest.raises(RuntimeError, match='outcome is unresolved'):
        runtime.call('apply')
    assert len(attempts) == 1
    assert json.loads((runtime.root / 'state.json').read_text())['state'] == 'needs_attention'
    assert runtime.rows['api']['Id'] == 'api-old'
