"""Exact-container quiescence adapter for an authorized PostgreSQL cutover.

The caller must hold the installation maintenance lock, durably record action
intent, drain mutations, and use the promotion barrier before choosing a restore
or resume path. This adapter does not authorize or execute a whole cutover.
It never recreates containers, changes images or modifies their configuration.
The management VPN daemon remains up; its existing fail-closed DB/lease behavior
still applies during a database outage. Its leases are never extended here.
"""

import hashlib
import json
from pathlib import PurePosixPath
import re
import subprocess


class ServiceStateError(RuntimeError):
    pass


WRITERS={
    'api':('uvicorn','platform_backend.app:create_app'),
    'vps':('python','-m','platform_vps_worker.main'),
    'projects':('python','-m','platform_projects_worker.main'),
    'data-access':('python','-m','platform_data_access_worker.main'),
    'data-infra':('python','-m','platform_data_infra_worker.main'),
    'delivery':('python','-m','platform_delivery_worker.main'),
    'documentation':('python','-m','platform_documentation_worker.main'),
}


def command(*args):
    try:
        result=subprocess.run(args,stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=125,check=True)
    except (subprocess.SubprocessError,OSError):
        # Do not expose Docker inspect output or environment credentials.
        raise ServiceStateError('Docker request failed; inspect the same container before retry') from None
    if len(result.stdout)>2*1024**2:raise ServiceStateError('Unexpected Docker response size')
    return result.stdout.strip()


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def mounts_digest(mounts):
    # Docker's effective mount list may be emitted in a different order by
    # consecutive inspect calls. Destinations are unique; their full records,
    # including source and RW mode, still participate in the hash.
    if (not isinstance(mounts, list) or any(not isinstance(m, dict) for m in mounts)
            or any(not isinstance(m.get('Destination'), str) or not m['Destination'] for m in mounts)
            or len({m['Destination'] for m in mounts}) != len(mounts)):
        raise ServiceStateError('Unexpected effective mount list')
    return digest(sorted(mounts, key=lambda m: m['Destination']))


class DockerServices:
    def __init__(self,project,runner=command):
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,95}',project):raise ServiceStateError('Invalid control project')
        self.project=project;self.runner=runner

    def _inspect(self,ident):
        if not re.fullmatch(r'[a-f0-9]{64}',ident):raise ServiceStateError('An exact Docker container ID is required')
        try:
            rows=json.loads(self.runner('docker','inspect','--type','container',ident))
            if not isinstance(rows,list) or len(rows)!=1:raise ValueError()
            row=rows[0];labels=row['Config']['Labels']
            if row['Id']!=ident or labels.get('com.docker.compose.project')!=self.project:raise ValueError()
            return row
        except (ValueError,TypeError,KeyError,IndexError):
            raise ServiceStateError('Container identity or control project differs') from None

    def _snapshot(self,row):
        config=row['Config'];labels=config['Labels'];state=row['State']
        return {'id':row['Id'],'name':row['Name'],'service':labels['com.docker.compose.service'],
            'imageId':row['Image'],'createdAt':row['Created'],
            'configHash':digest(config),'hostConfigHash':digest(row['HostConfig']),
            'mountsHash':mounts_digest(row['Mounts']),'running':state['Running'],
            'paused':state['Paused'],'restarting':state['Restarting'],'startedAt':state['StartedAt']}

    def capture(self):
        ids=self.runner('docker','ps','-aq','--no-trunc','--filter','label=com.docker.compose.project='+self.project).splitlines()
        groups={'writers':[],'preserved':[],'inactive':[]}
        for ident in ids:
            row=self._inspect(ident);snap=self._snapshot(row);role=snap['service'];cmd=row['Config'].get('Cmd') or []
            if snap['paused'] or snap['restarting']:raise ServiceStateError('Control service is paused or restarting')
            if not snap['running']:
                groups['inactive'].append(snap);continue
            if role in WRITERS:
                expected=WRITERS[role]
                normalized=[PurePosixPath(cmd[0]).name if cmd else '',*cmd[1:]]
                if normalized and normalized[0]=='python3':normalized[0]='python'
                if tuple(normalized[:len(expected)])!=expected:raise ServiceStateError('Unknown control writer command')
                if row['HostConfig'].get('RestartPolicy',{}).get('Name') not in ('no','unless-stopped'):
                    raise ServiceStateError('Writer restart policy must be reviewed before quiescence')
                groups['writers'].append(snap)
            elif role=='vpn' and tuple(cmd[:3]) in (('python','-m','platform_vpn_gateway.main'),('python3','-m','platform_vpn_gateway.main')):
                groups['preserved'].append(snap)
            elif role=='ui':groups['preserved'].append(snap)
            else:raise ServiceStateError('Unknown running service in the control project')
        return groups

    def _current(self,snapshot):
        row=self._inspect(snapshot['id']);actual=self._snapshot(row)
        immutable=('id','name','service','imageId','createdAt','configHash','hostConfigHash','mountsHash')
        if any(actual[k]!=snapshot[k] for k in immutable):raise ServiceStateError('Control container configuration changed')
        if actual['paused'] or actual['restarting']:raise ServiceStateError('Control container is paused or restarting')
        return actual

    def stop(self,snapshot):
        if snapshot['service'] not in WRITERS or snapshot['running'] is not True:
            raise ServiceStateError('Only a captured running writer may be quiesced')
        current=self._current(snapshot)
        if not current['running']:return {'id':snapshot['id'],'stopped':True,'alreadyStopped':True}
        if current['startedAt']!=snapshot['startedAt']:
            raise ServiceStateError('Writer process restarted since the drain snapshot')
        # Docker's daemon must not SIGKILL a busy worker when the client's
        # bounded observation expires. A timeout is an unresolved stop, never
        # permission to force-kill, restore or proceed with promotion.
        try:self.runner('docker','stop','--time','-1',snapshot['id'])
        except ServiceStateError:
            # A timeout is not terminal. Reconcile this exact immutable ID once;
            # never start/recreate a service as a side effect of observation.
            if self._current(snapshot)['running']:raise
        if self._current(snapshot)['running']:raise ServiceStateError('Writer did not stop')
        return {'id':snapshot['id'],'stopped':True,'alreadyStopped':False}

    def resume(self,snapshot):
        if snapshot['service'] not in WRITERS or snapshot['running'] is not True:
            raise ServiceStateError('An originally inactive or preserved service cannot be started')
        current=self._current(snapshot)
        if current['running']:return {'id':snapshot['id'],'running':True,'alreadyRunning':True}
        try:self.runner('docker','start',snapshot['id'])
        except ServiceStateError:
            if not self._current(snapshot)['running']:raise
        if not self._current(snapshot)['running']:raise ServiceStateError('Writer did not start')
        return {'id':snapshot['id'],'running':True,'alreadyRunning':False}

    def check_preserved(self,snapshots):
        for before in snapshots:
            current=self._current(before)
            if current['running']!=before['running'] or current['startedAt']!=before['startedAt']:
                raise ServiceStateError('Preserved service lifecycle changed')
