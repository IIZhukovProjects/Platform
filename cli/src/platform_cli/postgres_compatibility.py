"""Keep the old private PG endpoint as an owned, bounded nginx forwarder.

Used only by an authorized coordinator after the exact old PostgreSQL has
cleanly stopped, its restart disabled and its native generation fenced. No
image pull, PostgreSQL initialization, data/credential mount or network ACL
change is performed. The compatibility listener binds its explicit mesh IP.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from .postgres_endpoint_host import _directory
from .postgres_endpoints import compatibility_listener
from .postgres_host import command,inspect_container,_same_container
from .postgres_runtime import _read,_write


class CompatibilityError(RuntimeError):
    pass


class SourceForwarder:
    def __init__(self,*,root,plan_hash,source_root,source_container,native_fence,
                 address,port,target_address,target_port,image,runner=command):
        if (not re.fullmatch(r'[a-f0-9]{64}',plan_hash) or not re.fullmatch(r'sha256:[a-f0-9]{64}',image)
                or type(native_fence) is not int or native_fence<=0):
            raise CompatibilityError('Invalid captured compatibility scope')
        self.root=_directory(root,private=True)
        self.source_root=_directory(source_root,private=True)
        self.plan_hash,self.source,self.fence,self.image,self.runner=plan_hash,source_container,native_fence,image,runner
        self.config=compatibility_listener(address=address,port=port,target_address=target_address,target_port=target_port)
        self.name='pg-control-compat-'+plan_hash[:24]

    def _source_stopped(self):
        row=inspect_container(self.source['id'],self.runner)
        _same_container(self.source_root,self.source,row)
        if (row['State']['Running'] or row['State']['Status']!='exited' or row['State']['ExitCode']!=0
                or row['HostConfig']['RestartPolicy']['Name']!='no'
                or int(_read(self.source_root/'fence',limit=32))!=self.fence):
            raise CompatibilityError('Original source is not cleanly stopped and restart/native fenced')
        intent=json.loads(_read(self.source_root/'primary-move-fence.json',limit=8192))
        if intent.get('planHash')!=self.plan_hash:
            raise CompatibilityError('Native source fence belongs to another move')

    def _container(self):
        ids=self.runner('docker','ps','-aq','--no-trunc','--filter','name=^/'+self.name+'$').splitlines()
        if len(ids)>1:raise CompatibilityError('Ambiguous compatibility container')
        if not ids:return None
        row=inspect_container(ids[0],self.runner)
        cfg,hc=row['Config'],row['HostConfig']
        mounts=row['Mounts']
        if (row['Name']!='/'+self.name or row['Image']!=self.image
                or cfg.get('Labels',{}).get('platform.postgres.move')!=self.plan_hash
                or cfg.get('User')!='999:999' or cfg.get('Entrypoint')!=['nginx'] or cfg.get('Cmd')!=['-g','daemon off;']
                or hc.get('NetworkMode')!='host' or hc.get('ReadonlyRootfs') is not True
                or hc.get('Memory')!=64*1024**2 or hc.get('NanoCpus')!=100_000_000
                or hc.get('CapDrop')!=['ALL'] or hc.get('SecurityOpt') not in (['no-new-privileges'],['no-new-privileges:true'])
                or hc.get('Tmpfs')!={'/tmp':'rw,noexec,nosuid,size=8m'}
                or hc.get('RestartPolicy')!={'Name':'unless-stopped','MaximumRetryCount':0}
                or len(mounts)!=1 or mounts[0].get('Type')!='bind' or mounts[0].get('Source')!=str(self.root/'nginx.conf')
                or mounts[0].get('Destination')!='/etc/nginx/nginx.conf' or mounts[0].get('RW') is not False):
            raise CompatibilityError('Compatibility container is outside the owned bounded configuration')
        return row

    def ensure(self):
        self._source_stopped()
        if self.runner('docker','image','inspect','--format','{{.Id}}',self.image).strip()!=self.image:
            raise CompatibilityError('Pinned compatibility image must already be cached')
        owner=json.dumps(dict(planHash=self.plan_hash,name=self.name),sort_keys=True).encode()
        try:previous=_read(self.root/'owner.json',limit=8192)
        except FileNotFoundError:_write(self.root/'owner.json',owner)
        else:
            if previous!=owner:raise CompatibilityError('Compatibility directory belongs to another plan')
        config=self.root/'nginx.conf'
        if config.exists() or config.is_symlink():
            if (config.resolve()!=config or not stat.S_ISREG(config.stat().st_mode)
                    or config.stat().st_uid!=os.geteuid() or config.read_bytes()!=self.config):
                raise CompatibilityError('Owned compatibility configuration changed')
        else:_write(config,self.config)
        os.chmod(config,0o644)
        with config.open('rb') as stream:os.fsync(stream.fileno())
        row=self._container()
        if row is None:
            self.runner('docker','create','--name',self.name,'--label','platform.postgres.move='+self.plan_hash,
                '--network','host','--read-only','--user','999:999','--cap-drop','ALL',
                '--security-opt','no-new-privileges:true','--tmpfs','/tmp:rw,noexec,nosuid,size=8m',
                '--memory',str(64*1024**2),'--cpus','0.1','--restart','unless-stopped',
                '--mount','type=bind,src='+str(config)+',dst=/etc/nginx/nginx.conf,readonly',
                '--entrypoint','nginx',self.image,'-g','daemon off;')
            row=self._container()
        if row is None:raise CompatibilityError('Compatibility create outcome is unconfirmed')
        if not row['State']['Running']:
            self.runner('docker','start',row['Id'])
        return self.observe()

    def observe(self):
        self._source_stopped()
        row=self._container()
        if row is None or not row['State']['Running'] or row['State']['Paused'] or row['State']['Restarting']:
            raise CompatibilityError('Assigned compatibility container is not steadily running')
        if sha256((self.root/'nginx.conf').read_bytes()).digest()!=sha256(self.config).digest():
            raise CompatibilityError('Owned compatibility file no longer matches')
        mounted=self.runner('docker','exec',row['Id'],'sha256sum','/etc/nginx/nginx.conf').split()
        if not mounted or mounted[0]!=sha256(self.config).hexdigest():
            raise CompatibilityError('Mounted compatibility configuration differs')
        return dict(running=True,containerId=row['Id'],imageId=self.image,configHash=sha256(self.config).hexdigest())
