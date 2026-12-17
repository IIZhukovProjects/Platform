import json
from contextlib import contextmanager
from types import SimpleNamespace
from pathlib import Path

import httpx
import pytest
from platform_cli.client import ClientError
from platform_cli.instance import Topology, wizard
from platform_cli.main import parser
from platform_cli.instance_access import AccessProfile, credential_arguments
from platform_cli import instance_update as update
from platform_cli.instance_remote import candidate, code_volume


def test_source_cache_clones_once_and_rejects_symlink(tmp_path, monkeypatch):
    from platform_cli.instance import cached_source
    calls = []
    def clone(argv, **kwargs):
        calls.append(argv)
        Path(argv[-1]).mkdir()
    monkeypatch.setattr('platform_cli.instance.subprocess.run', clone)
    cached = cached_source(tmp_path, 'https://example.org/platform.git')
    assert cached_source(tmp_path, 'https://example.org/platform.git') == cached
    assert len(calls) == 1 and calls[0][:4] == ['git', 'clone', '--bare', '--']
    assert cached.parent.stat().st_mode & 0o777 == 0o700
    cached.rmdir()
    cached.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ClientError, match='symlink'):
        cached_source(tmp_path, 'https://example.org/platform.git')


def test_installed_cli_does_not_require_existing_checkout():
    args = parser().parse_args(['instance', 'redeploy', 'prod', '--component', 'ui'])
    assert args.repo is None and args.repository is None


def test_configuration_release_reads_committed_helper_without_building_archive(tmp_path, monkeypatch):
    import subprocess
    from platform_cli import instance
    repo = tmp_path / 'repository'; repo.mkdir()
    helper = repo / 'cli/src/platform_cli/instance_remote.py'
    helper.parent.mkdir(parents=True)
    helper.write_bytes(b'committed helper')
    subprocess.run(['git', 'init', str(repo)], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=QA', '-c', 'user.email=qa@example.invalid',
        '-c', 'core.hooksPath=/dev/null', 'commit', '--no-gpg-sign', '-m', 'QA helper'], check=True, capture_output=True)
    helper.write_bytes(b'dirty helper must not be used')
    calls, original = [], subprocess.run
    def recorded(argv, **kwargs):
        calls.append(argv)
        return original(argv, **kwargs)
    monkeypatch.setattr(instance.subprocess, 'run', recorded)
    with instance.release(repo, 'HEAD', helper_only=True) as (sha, archive, prepared):
        assert len(sha) == 40 and archive is None
        assert prepared.read_bytes() == b'committed helper'
        assert prepared.stat().st_mode & 0o777 == 0o600
        assert not list(prepared.parent.glob('*.tgz'))
    assert not prepared.exists()
    assert not any('archive' in argv for argv in calls)


def test_configuration_only_stages_only_helper_and_retains_code_state(tmp_path, monkeypatch, capsys):
    core = '192.0.2.1'
    topology = Topology('fleet', [core], [core], [core], [], core, core)
    profile = AccessProfile(tmp_path, 'fleet')
    profile.data['controlToken'] = 'qa-only-control-token'
    helper = tmp_path / 'committed-helper.py'; helper.write_text('committed QA helper')
    uploads, calls = [], []
    class Node:
        def read(self, path):
            if path.endswith('/state.json'):
                return b'{"state":"applied"}'
            return json.dumps({'services': {
                'api': {'environment': {'PLATFORM_CONTROL_TOKEN': 'qa-only-control-token'}},
                'data-infra': {'image': 'old-production-image'},
            }}).encode()
        def put(self, source, destination):
            uploads.append((source, destination))
        def command(self, *argv, **kwargs):
            calls.append(argv)
            if argv[0] == 'mkdir': return ''
            if argv[-1] == 'prepare':
                request = json.loads(next(source for source, target in uploads if target.endswith('/request.json')))
                assert request['images'] == {'data-infra': '@current'}
                assert request['configurationOnly'] and request['cliSource'] == 'a' * 40
                assert 'source' not in request
                return '{"state":"prepared","configurationOnly":true,"codeUpdated":false}'
            assert argv[-1] == 'confirm'
            return '{"state":"committed"}'
        @contextmanager
        def forward(self, *args): yield 12345
    @contextmanager
    def connect(addresses, **kwargs):
        assert addresses == [core]
        yield {core: Node()}
    monkeypatch.setattr(profile, 'connect', connect)
    monkeypatch.setattr(update, 'stage', lambda *a, **k: pytest.fail('Configuration must never build/stage code'))
    monkeypatch.setattr(update, 'build_ui_locally', lambda *a, **k: pytest.fail('Configuration must never build locally'))
    class API:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def post(self, path, **kwargs):
            assert path == '/api/v1/vps/core-id/commands'
            assert kwargs['json']['argv'][0] == 'systemd-run'
            return httpx.Response(202, json={'data': {'id': 'qa-audited-operation'}}, request=httpx.Request('POST', 'http://qa'+path))
    monkeypatch.setattr(update.httpx, 'Client', API)
    args = SimpleNamespace(component='data-infra', configuration_only=True, sync_database_endpoint=True,
        on=[core], build_locally=False, cache_enabled=None, remove_source_overrides=False,
        recovery=False, config_dir=tmp_path)
    state = {'commit': 'production-code', 'componentCommits': {'data-infra': 'old-worker-code'},
             'hostsState': {core: {'id': 'core-id'}}}
    original = json.loads(json.dumps(state))
    receipt = update.redeploy(args, topology, state, profile, 'a' * 40, None, helper=helper)
    assert state == original and receipt['configurationOnly'] and receipt['codeUpdated'] is False
    assert 'source' not in receipt and receipt['cliSource'] == 'a' * 40
    assert len(uploads) == 2 and uploads[0][0] == helper
    assert {Path(target).name for _, target in uploads} == {'rollout.py', 'request.json'}
    assert 'Configured' in capsys.readouterr().out
    assert not any('docker' in argv or 'tar' in argv for argv in calls)


@pytest.mark.parametrize('same_dependencies', [True, False])
def test_api_update_reuses_dependencies_only_for_identical_manifests(tmp_path, same_dependencies):
    import hashlib
    contents = b'test dependency manifest'
    calls = []
    class Node:
        def put(self, *args): pass
        def read(self, path): return contents
        def command(self, *args, **kwargs):
            calls.append(args)
            if args[:3] == ('docker', 'image', 'inspect'): return 'sha256:' + 'b'*64
            if args[:2] == ('docker', 'run') and '--entrypoint=python' in args:
                digest = hashlib.sha256(contents).hexdigest() if same_dependencies else 'changed'
                return json.dumps({p:digest for p in ['agent/pyproject.toml','backend/pyproject.toml']})
            return ''
    archive = tmp_path/'source.tgz';archive.write_bytes(b'archive')
    update.stage(Node(),'/rollout',archive,'a'*40,['api'],'old-api')
    build = next(c for c in calls if 'build' in c)
    assert '--build-arg' in build
    assert '--target=installation' not in build
    assert ('DEPENDENCY_OPTIONS=--no-deps' in build) is same_dependencies


def test_local_access_stays_private_and_only_saves_password_file_reference(tmp_path):
    p=tmp_path/'root-password';p.write_text('test-only-password')
    profile=AccessProfile(tmp_path,'prod')
    args=SimpleNamespace(password_file=['192.0.2.1='+str(p)],identity_file=[])
    auth=credential_arguments(args,profile,['192.0.2.1'])
    profile.remember('192.0.2.1',auth['192.0.2.1'],'SHA256:test')
    profile.save()
    assert profile.path.stat().st_mode & 0o777 == 0o600
    assert profile.path.parent.stat().st_mode & 0o777 == 0o700
    assert 'test-only-password' not in profile.path.read_text()
    assert not list((tmp_path/'instances').glob('*.json'))
    profile.path.chmod(0o644)
    with pytest.raises(ClientError,match='0600'):AccessProfile(tmp_path,'prod')


def test_install_accepts_addresses_and_existing_password_without_address_prompt(monkeypatch):
    args=parser().parse_args(['instance','install','prod','--hosts','192.0.2.1'])
    assert args.hosts==['192.0.2.1']
    answers=iter(['1','1','','1','1','','-'])
    monkeypatch.setattr('builtins.input',lambda _:next(answers))
    monkeypatch.setattr('getpass.getpass',lambda _:pytest.fail('Password already supplied'))
    topology,passwords=wizard('prod',args.hosts,{'192.0.2.1':'test-only-password'})
    assert topology.private and topology.hosts==args.hosts and passwords['192.0.2.1']=='test-only-password'


def test_image_candidate_preserves_all_other_services_and_data_volumes():
    old={'services':{'api':{'image':'old-api','environment':{'secret':'test-secret'},'volumes':['/data:/state']},'ui':{'image':'old-ui','environment':{'UPSTREAM':'api:8000'}}}}
    new=candidate(old,{'ui':'new-ui'},'a'*40)
    assert new['services']['api']==old['services']['api']
    assert old['services']['ui']['image']=='old-ui'
    assert new['services']['ui']['environment']==old['services']['ui']['environment']
    assert code_volume('file.py:/usr/local/lib/python3.12/site-packages/platform_backend/app.py:ro')
    assert not code_volume('/data:/state')
    old['services']['api']['volumes'].append('hotfix:/app/backend/app.py:ro')
    with pytest.raises(ValueError,match='source overrides'):candidate(old,{'api':'new-api'},'a'*40)
    assert candidate(old,{'api':'new-api'},'a'*40,True)['services']['api']['volumes']==['/data:/state']


def test_ui_binding_uses_the_actual_private_bind_address():
    assert update.ui_url({'ports':[{'target':80,'published':18101,'host_ip':'10.77.0.5'}]})=='http://10.77.0.5:18101'
    assert update.ui_url({'ports':['127.0.0.1:8080:80']})=='http://127.0.0.1:8080'
    with pytest.raises(ClientError):update.ui_url({})


@pytest.mark.parametrize('bad_public',[False,True])
@pytest.mark.parametrize('timer_mode', ['default', 'disabled', 'unacknowledged'])
def test_ui_redeploy_never_contacts_database_hub_and_preserves_audited_intent(tmp_path,monkeypatch,bad_public,timer_mode):
    hub,core='192.0.2.1','192.0.2.2';topology=Topology('prod',[hub,core],[hub],[core],[],core,hub,domain='platform.example.org',acme_email='admin@example.org')
    profile=AccessProfile(tmp_path,'prod');profile.data['controlToken']='test-only-control-token';profile.data['hosts'][core]={'password':'test-only-root','fingerprint':'SHA256:test'};profile.save()
    events=[]
    class Node:
        key='SHA256:test';client=SimpleNamespace(close=lambda:None)
        def read(self,path):
            if path.endswith('/state.json'):return json.dumps({'state':'applied','indexHash':'expected','containers':{'ui':'new'}}).encode()
            return json.dumps({'services':{'api':{'environment':{'PLATFORM_CONTROL_TOKEN':'test-only-control-token'}},'ui':{'ports':[{'target':80,'published':18101,'host_ip':'10.77.0.5'}]}}}).encode()
        def put(self,*args):
            events.append(('put',args[1]))
            if args[1].endswith('/request.json'):
                request = json.loads(args[0])
                if timer_mode == 'default':
                    assert 'rollbackTimer' not in request
                else:
                    assert request['rollbackTimer'] is False
        def command(self,*args,**kw):
            mode=args[-1];events.append(('remote',mode))
            if mode == 'prepare':
                prepared = {'state': 'prepared'}
                if timer_mode == 'disabled':
                    prepared['rollbackTimer'] = False
                return json.dumps(prepared)
            if mode=='status':return json.dumps({'state':'applied','indexHash':'expected','containers':{'ui':'new'}})
            if mode=='confirm':return json.dumps({'state':'committed'})
            raise AssertionError(args)
        @contextmanager
        def forward(self,*_):yield 12345
    def connect(address,password,**kwargs):
        assert address==core,'Database hub must not be used by a UI rollout';events.append(('connect',address));return Node()
    monkeypatch.setattr('platform_cli.instance_access.open_host',connect)
    monkeypatch.setattr(update,'stage',lambda *args:{'ui':'new-ui'})
    monkeypatch.setattr(update,'public_index',lambda *_:'wrong' if bad_public else 'expected')
    class API:
        def __init__(self,**kwargs):assert kwargs['headers']['Authorization']=='Bearer test-only-control-token'
        def __enter__(self):return self
        def __exit__(self,*_):pass
        def post(self,path,**kwargs):
            assert path=='/api/v1/vps/core-id/commands';assert kwargs['json']['argv'][0]=='systemd-run';events.append(('audit',kwargs['headers']['Idempotency-Key']));return httpx.Response(202,json={'data':{'id':'operation-test'}},request=httpx.Request('POST','http://test'+path))
    monkeypatch.setattr(update.httpx,'Client',API)
    args=SimpleNamespace(component='ui',on=None,recovery=False,config_dir=tmp_path,remove_source_overrides=False,
        no_auto_rollback=timer_mode != 'default')
    state={'pins':{core:'SHA256:test'},'hostsState':{core:{'id':'core-id'}},'commit':'old'}
    if timer_mode == 'unacknowledged':
        with pytest.raises(ClientError, match='did not acknowledge'):
            update.redeploy(args, topology, state, profile, 'a' * 40, Path('unused'))
        assert not any(event[0] == 'audit' for event in events)
        return
    if bad_public:
        with pytest.raises(ClientError,match='another UI'):update.redeploy(args,topology,state,profile,'a'*40,Path('unused'))
        assert ('remote','confirm') not in events
    else:
        result=update.redeploy(args,topology,state,profile,'a'*40,Path('unused'));assert result['state']=='committed'
        assert state['commit']=='old' and state['componentCommits']['ui']=='a'*40
    assert len([e for e in events if e[0]=='audit'])==1
    receipt_path, = (tmp_path/'rollouts/prod').glob('*.json')
    receipt = json.loads(receipt_path.read_text())
    if timer_mode == 'disabled':
        assert receipt['rollbackTimer'] is False
        assert receipt['hosts'][core]['prepared']['rollbackTimer'] is False
    else:
        assert 'rollbackTimer' not in receipt


def test_initial_install_caches_configuration_before_starting_bootstrap(monkeypatch):
    from platform_cli.installation import Installation
    class Hub:
        def read(self,*_):raise FileNotFoundError
        def put(self,*_):pass
    topology=Topology('prod',['192.0.2.1'],['192.0.2.1'],['192.0.2.1'],[],'192.0.2.1','192.0.2.1')
    install=Installation(topology,{'192.0.2.1':Hub()},'a'*40);saved=[]
    install.configuration_saved=lambda value:saved.append(value)
    def interrupted():raise RuntimeError('Simulated bootstrap interruption')
    install.start_bootstrap=interrupted
    with pytest.raises(RuntimeError,match='interruption'):install.install({},None)
    assert saved[0]['PLATFORM_CONTROL_TOKEN'] and saved[0]['PLATFORM_ENCRYPTION_KEY']


@pytest.mark.parametrize('jump', ['', '192.0.2.1'])
def test_resume_verifies_existing_rollout_without_resubmitting_command(tmp_path, monkeypatch, jump):
    address='192.0.2.1'
    topology=Topology('prod',[address],[address],[address],[],address,address,jump=jump)
    history=tmp_path/'rollouts/prod/run.json';history.parent.mkdir(parents=True)
    original={'id':'run','source':'a'*40,'component':'ui','state':'needs_attention','hosts':{address:{'root':'/test/run','requesting':True,'audit':{'operationId':'original'}}}}
    history.write_text(json.dumps(original));calls=[]
    class Node:
        def read(self,path):
            assert path=='/test/run/state.json'
            return json.dumps({'state':'applied','indexHash':'expected'}).encode()
        def command(self,*argv):
            assert argv[-1]=='confirm';calls.append('confirm')
            return json.dumps({'state':'committed','indexHash':'expected'})
    class Profile:
        @contextmanager
        def connect(self,addresses,**kwargs):
            assert addresses==[address] and kwargs.get('jump')==jump
            yield {address:Node()}
    monkeypatch.setattr(update,'public_index',lambda *_:'expected')
    monkeypatch.setattr(update,'schedule',lambda *a,**kw:pytest.fail('Resume must not resubmit'))
    state={'commit':'old'}
    receipt=update.resume(SimpleNamespace(config_dir=tmp_path,rollout='run'),topology,state,Profile())
    assert calls==['confirm'] and receipt['state']=='committed'
    assert receipt['hosts'][address]['audit']['operationId']=='original'
    assert state['commit']=='old' and state['componentCommits']['ui']=='a'*40


@pytest.mark.parametrize('jump', ['', '192.0.2.1'])
def test_redeploy_preserves_configured_jump_and_host_pins_before_any_host_action(tmp_path, jump):
    address='192.0.2.1'
    topology=Topology('prod',[address],[address],[address],[],address,address,jump=jump)
    pins={address:'pinned-public-key'}
    class ReachedConnection(Exception):pass
    class Profile:
        data={}
        @contextmanager
        def connect(self, addresses, **kwargs):
            assert addresses==[address]
            assert kwargs['pins']==pins and kwargs['jump']==jump
            raise ReachedConnection
            yield {}
    args=SimpleNamespace(component='vps',config_dir=tmp_path,on=[address],recovery=False,remove_source_overrides=False)
    with pytest.raises(ReachedConnection):
        update.redeploy(args,topology,{'pins':pins},Profile(),'a'*40,None)
