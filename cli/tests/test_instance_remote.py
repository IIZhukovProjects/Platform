import copy,json,sys
from io import BytesIO
from types import SimpleNamespace
import pytest
from platform_cli import instance_remote as remote


@pytest.fixture
def runtime(tmp_path,monkeypatch):
    root=tmp_path/'rollout';root.mkdir();live=tmp_path/'live';live.mkdir();(live/'lock').touch();(live/'fence').write_text('10')
    compose={'services':{'api':{'image':'api-old','environment':{'AUTH':'test-only-token'}},'ui':{'image':'ui-old','environment':{'UPSTREAM':'api'}}}}
    (live/'compose.json').write_text(json.dumps(compose));(live/'bundle.hash').write_text('old')
    request={'live':str(live),'project':'pd-test','source':'a'*40,'images':{'ui':'ui-new'},'removeOverrides':False,'uiUrl':'http://127.0.0.1:8080'}
    (root/'request.json').write_text(json.dumps(request));events=[]
    def row(role):
        return {'Id':role+'-old','Image':role+'-old-image','State':{'Running':True,'StartedAt':'old'},'Config':{'Env':['AUTH=test-only-token'] if role=='api' else ['UPSTREAM=api'],'Cmd':['serve'],'Entrypoint':None,'Labels':{'com.docker.compose.service':role}},'HostConfig':{'NetworkMode':'host','PortBindings':{},'Memory':0,'NanoCpus':0},'Mounts':[]}
    rows={'api':row('api'),'ui':row('ui')}
    def command(argv,timeout=120):
        events.append(argv)
        if argv[:3]==['docker','ps','-aq']:return b'api\nui\n'
        if argv[:2]==['docker','inspect']:
            if argv[2:] == ['api','ui']:return json.dumps(list(rows.values())).encode()
            return json.dumps([v for v in rows.values() if v['Id']==argv[2]]).encode()
        if argv[:3]==['docker','image','inspect']:return json.dumps([{'Id':'ui-new-image','Config':{'Labels':{'platform.source':'a'*40}}}]).encode()
        if argv[:2]==['docker','kill']:rows['ui']['State']['Running']=False;return b''
        if argv[0] in ('systemd-run','systemctl'):return b''
        raise AssertionError(argv)
    def run(argv,**kwargs):
        assert argv[:2]==['docker','compose']
        spec=json.loads((live/'compose.json').read_text())['services']['ui'];rows['ui']['Id']='ui-new';rows['ui']['Image']='ui-new-image' if spec['image']=='ui-new' else 'ui-old-image';rows['ui']['State']['Running']=True;rows['ui']['Config']['Labels']['platform.source']='a'*40
        return SimpleNamespace(returncode=0)
    def urlopen(*args,**kwargs):
        value=BytesIO(b'ui');value.status=200;return value
    monkeypatch.setattr(remote,'command',command);monkeypatch.setattr(remote.subprocess,'run',run);monkeypatch.setattr(remote.urllib.request,'urlopen',urlopen)
    def call(mode):monkeypatch.setattr(sys,'argv',['rollout',str(root),mode]);remote.main()
    return SimpleNamespace(root=root,live=live,rows=rows,events=events,call=call)


def test_prepare_apply_confirm_preserves_api_and_has_independent_rollback(runtime):
    before=copy.deepcopy(runtime.rows['api']);runtime.call('prepare');runtime.call('apply')
    assert json.loads((runtime.root/'state.json').read_text())['state']=='applied'
    assert runtime.rows['api']==before
    assert any(a[0]=='systemd-run' and '--on-active=15m' in a for a in runtime.events)
    runtime.call('confirm');assert json.loads((runtime.root/'state.json').read_text())['state']=='committed'
    assert any(a[:2]==['systemctl','stop'] for a in runtime.events)


def test_foreign_fence_rejects_apply_before_stopping_any_service(runtime):
    runtime.call('prepare');(runtime.live/'fence').write_text('11')
    with pytest.raises(AssertionError):runtime.call('apply')
    assert not any(a[:2]==['docker','kill'] for a in runtime.events)


def test_unselected_container_change_rejects_update(runtime):
    runtime.call('prepare');runtime.rows['api']['Id']='other-api'
    with pytest.raises(AssertionError):runtime.call('apply')
    assert not any(a[:2]==['docker','kill'] for a in runtime.events)


def test_status_is_readable_while_apply_holds_runtime_lock(runtime):
    import fcntl
    runtime.call('prepare')
    with (runtime.live/'lock').open('rb') as guard:
        fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
        runtime.call('status')
