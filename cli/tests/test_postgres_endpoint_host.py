from hashlib import sha256
import os
from pathlib import Path
from copy import deepcopy

import pytest
from platform_cli import postgres_endpoint_host as host


def fixture(tmp_path,*,bound=False):
    root=tmp_path/'host';root.mkdir(mode=0o700)
    receipts=root/'receipts';receipts.mkdir(mode=0o700)
    path=root/'nginx.conf' if bound else root/'config.env'
    original=b'old config\nseparate-vpn-stream unchanged\n'
    path.write_bytes(original);path.chmod(0o644 if bound else 0o600)
    info=path.stat()
    kwargs=dict(expected_hash=sha256(original).hexdigest(),desired=b'new config\nseparate-vpn-stream unchanged\n',
        receipt_directory=receipts,plan_hash='a'*64,preserve_inode=bound,
        expected_identity=(info.st_dev,info.st_ino) if bound else None)
    return path,original,kwargs


def test_bound_file_update_reaches_an_existing_open_inode_and_retains_private_original(tmp_path):
    path,original,args=fixture(tmp_path,bound=True)
    with path.open('rb') as bound:
        inode=path.stat().st_ino
        assert not host.replace_existing(path,**args)['alreadyMatched']
        assert path.stat().st_ino==inode and bound.read()==args['desired']
    backup=next(args['receipt_directory'].glob('*.original'))
    assert backup.read_bytes()==original and backup.stat().st_mode&0o777==0o600
    assert path.stat().st_mode&0o777==0o644
    assert host.replace_existing(path,**args)['alreadyMatched']


def test_canonical_file_is_atomic_and_keeps_old_inode_unchanged(tmp_path):
    path,original,args=fixture(tmp_path)
    with path.open('rb') as old:
        before=path.stat().st_ino
        host.replace_existing(path,**args)
        assert old.read()==original and path.stat().st_ino!=before
    assert path.read_bytes()==args['desired'] and path.stat().st_mode&0o777==0o600


def test_lost_atomic_replace_reply_reconciles_same_owned_result_without_rewrite(tmp_path,monkeypatch):
    path,original,args=fixture(tmp_path)
    real=host.os.replace
    def lost(source,target):
        real(source,target)
        if Path(target)==path:raise OSError('reply lost after actual replacement')
    monkeypatch.setattr(host.os,'replace',lost)
    with pytest.raises(OSError):host.replace_existing(path,**args)
    inode=path.stat().st_ino
    assert host.replace_existing(path,**args)['alreadyMatched']
    assert path.stat().st_ino==inode


def test_partial_bound_write_stays_pending_and_cannot_overwrite_unknown_bytes(tmp_path,monkeypatch):
    path,original,args=fixture(tmp_path,bound=True)
    args['desired']=b'new upstream and changed port\nseparate-vpn-stream unchanged\n'
    real=host.os.pwrite
    def partial(fd,value,offset):
        real(fd,value[:3],offset)
        raise OSError('partial write')
    monkeypatch.setattr(host.os,'pwrite',partial)
    with pytest.raises(OSError):host.replace_existing(path,**args)
    partial_bytes=path.read_bytes()
    assert partial_bytes!=original and partial_bytes!=args['desired']
    with pytest.raises(host.EndpointHostError,match='partial write'):host.replace_existing(path,**args)
    assert path.read_bytes()==partial_bytes
    assert next(args['receipt_directory'].glob('*.original')).read_bytes()==original


@pytest.mark.parametrize('change',['bytes','inode','symlink','receipt'])
def test_unknown_changes_do_not_replace_endpoint(tmp_path,change):
    path,original,args=fixture(tmp_path,bound=True)
    if change=='bytes':path.write_bytes(b'changed elsewhere')
    elif change=='inode':
        replacement=path.with_suffix('.new');replacement.write_bytes(original);replacement.chmod(0o644);os.replace(replacement,path)
    elif change=='symlink':
        target=path.with_suffix('.outside');target.write_bytes(original);path.unlink();path.symlink_to(target)
    else:
        host.replace_existing(path,**args)
        args['plan_hash']='b'*64
    before=path.read_bytes()
    with pytest.raises(host.EndpointHostError):host.replace_existing(path,**args)
    assert path.read_bytes()==before


def reload_fixture(tmp_path,monkeypatch):
    path,_,args=fixture(tmp_path,bound=True)
    expected={key:key for key in ('id','imageId','createdAt','startedAt','configHash','hostConfigHash','mountsHash','restartPolicy')}
    expected['id']='a'*64
    row={'State':{'Pid':100,'Running':True,'Paused':False,'Restarting':False},
         'Mounts':[{'Type':'bind','Source':str(path),'Destination':'/etc/nginx/nginx.conf','RW':False}]}
    monkeypatch.setattr(host,'capture_container',lambda *a:deepcopy(expected))
    monkeypatch.setattr(host,'inspect_container',lambda *a:deepcopy(row))
    class Docker:
        def __init__(self):self.hups=0;self.worker=101;self.lose=False;self.mounted=sha256(path.read_bytes()).hexdigest()
        def __call__(self,*a):
            if a[:2]==('docker','top'):
                return 'PID PPID COMMAND\n100 1 nginx: master process\n'+str(self.worker)+' 100 nginx: worker process\n'
            if 'sha256sum' in a:return self.mounted+'  /etc/nginx/nginx.conf'
            if a[:2]==('docker','kill'):
                self.hups+=1;self.worker=102
                if self.lose:raise OSError('HUP sent, response lost')
            return ''
    docker=Docker()
    kwargs=dict(expected=expected,expected_hash=docker.mounted,receipt_directory=args['receipt_directory'],
                plan_hash='a'*64,runner=docker,timeout=.1)
    return path,kwargs,docker,row


def test_reload_requires_separate_route_proof_and_never_acks_a_worker_alone(tmp_path,monkeypatch):
    path,args,docker,_=reload_fixture(tmp_path,monkeypatch)
    result=host.reload_bound_nginx(path,**args)
    assert result['newWorkerPids']==[102] and result['routeProofRequired']
    assert 'verified' not in result and docker.hups==1


def test_lost_hup_reply_observes_owned_intent_without_sending_another_signal(tmp_path,monkeypatch):
    path,args,docker,_=reload_fixture(tmp_path,monkeypatch);docker.lose=True
    with pytest.raises(OSError):host.reload_bound_nginx(path,**args)
    assert host.reload_bound_nginx(path,**args)['newWorkerObserved']
    assert docker.hups==1


def test_replaced_bind_inode_is_detected_before_hup(tmp_path,monkeypatch):
    path,args,docker,_=reload_fixture(tmp_path,monkeypatch)
    docker.mounted='b'*64
    with pytest.raises(host.EndpointHostError,match='Mounted nginx inode'):
        host.reload_bound_nginx(path,**args)
    assert docker.hups==0
