from copy import deepcopy
from hashlib import sha256
import json

import pytest
from platform_cli import postgres_compatibility as compat
from platform_cli.postgres_host import capture_container
from .test_postgres_host import pg_container,root_with_hba


def build(tmp_path):
    source,_=root_with_hba(tmp_path)
    (source/'fence').write_text('42000000');(source/'fence').chmod(0o600)
    (source/'primary-move-fence.json').write_text(json.dumps({'planHash':'a'*64}))
    (source/'primary-move-fence.json').chmod(0o600)
    root=tmp_path/'compatibility';root.mkdir(mode=0o700)
    pg=pg_container(source)
    class Docker:
        def __init__(self):self.proxy=None;self.calls=[];self.lost_create=False
        def __call__(self,*args):
            self.calls.append(args)
            if args[:2]==('docker','inspect'):
                return json.dumps([pg if args[-1]=='a'*64 else self.proxy])
            if args[:3]==('docker','image','inspect'):return 'sha256:'+'1'*64
            if args[:2]==('docker','ps'):return 'b'*64 if self.proxy else ''
            if args[:2]==('docker','create'):
                self.proxy=dict(Id='b'*64,Name='/pg-control-compat-'+'a'*24,Image='sha256:'+'1'*64,
                    Config=dict(Labels={'platform.postgres.move':'a'*64},User='999:999',Entrypoint=['nginx'],Cmd=['-g','daemon off;']),
                    HostConfig=dict(NetworkMode='host',ReadonlyRootfs=True,Memory=64*1024**2,NanoCpus=100_000_000,
                        CapDrop=['ALL'],SecurityOpt=['no-new-privileges:true'],Tmpfs={'/tmp':'rw,noexec,nosuid,size=8m'},
                        RestartPolicy={'Name':'unless-stopped','MaximumRetryCount':0}),
                    Mounts=[dict(Type='bind',Source=str(root/'nginx.conf'),Destination='/etc/nginx/nginx.conf',RW=False)],
                    State=dict(Running=False,Paused=False,Restarting=False))
                if self.lost_create:raise OSError('Created, reply lost')
                return 'b'*64
            if args[:2]==('docker','start'):self.proxy['State']['Running']=True;return 'b'*64
            if args[:2]==('docker','exec'):return sha256((root/'nginx.conf').read_bytes()).hexdigest()+' /etc/nginx/nginx.conf'
            raise AssertionError('Unexpected Docker command')
    docker=Docker();captured=capture_container('a'*64,docker)
    pg['State'].update(Running=False,Status='exited',ExitCode=0)
    pg['HostConfig']['RestartPolicy']={'Name':'no','MaximumRetryCount':0}
    instance=compat.SourceForwarder(root=root,plan_hash='a'*64,source_root=source,source_container=captured,native_fence=42000000,
        address='10.77.0.5',port=28600,target_address='10.77.0.4',target_port=28000,image='sha256:'+'1'*64,runner=docker)
    return instance,docker,pg


def test_running_original_source_prevents_compatibility_creation(tmp_path):
    instance,docker,pg=build(tmp_path);pg['State']['Running']=True
    with pytest.raises(compat.CompatibilityError,match='Original source'):instance.ensure()
    assert not any(c[:2]==('docker','create') for c in docker.calls)


def test_lost_create_reply_reuses_the_same_owned_container(tmp_path):
    instance,docker,pg=build(tmp_path);docker.lost_create=True
    with pytest.raises(OSError):instance.ensure()
    assert instance.ensure()['running']
    assert sum(c[:2]==('docker','create') for c in docker.calls)==1
    assert sum(c[:2]==('docker','start') for c in docker.calls)==1
    assert (instance.root/'nginx.conf').stat().st_mode&0o777==0o644


def test_unowned_container_cannot_be_started_or_modified(tmp_path):
    instance,docker,pg=build(tmp_path);instance.ensure()
    docker.proxy['Config']['Labels']['platform.postgres.move']='b'*64
    docker.proxy['State']['Running']=False;before=len(docker.calls)
    with pytest.raises(compat.CompatibilityError,match='outside the owned'):instance.ensure()
    assert not any(c[:2] in (('docker','start'),('docker','create'),('docker','rm')) for c in docker.calls[before:])
