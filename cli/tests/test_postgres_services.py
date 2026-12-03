from copy import deepcopy
import json
import pytest
from platform_cli.postgres_services import DockerServices,ServiceStateError

PROJECT='pd-ctl-fixture'


def container(role,ident='a'*64,running=True):
    commands={'api':['uvicorn','platform_backend.app:create_app','--factory'],
        'vps':['python','-m','platform_vps_worker.main'],
        'vpn':['python','-m','platform_vpn_gateway.main'],'ui':['nginx']}
    return {'Id':ident,'Name':'/fixture-'+role,'Image':'sha256:'+'1'*64,'Created':'original-created',
        'Config':{'Cmd':commands.get(role,['unknown']),'Env':['DATABASE_URL=private-fixture-value'],
            'Labels':{'com.docker.compose.project':PROJECT,'com.docker.compose.service':role}},
        'HostConfig':{'RestartPolicy':{'Name':'unless-stopped'}},'Mounts':[{'Source':'/fixture/state','Destination':'/state'}],
        'State':{'Running':running,'Paused':False,'Restarting':False,'StartedAt':'original-start'}}


class Docker:
    def __init__(self,*rows):self.rows={r['Id']:r for r in rows};self.calls=[];self.fail_after=None
    def __call__(self,*args):
        self.calls.append(args)
        if args[:2]==('docker','ps'):
            return '\n'.join(self.rows if '--no-trunc' in args else [ident[:12] for ident in self.rows])
        if args[:2]==('docker','inspect'):
            if args[-1] not in self.rows:raise ServiceStateError('missing')
            return json.dumps([self.rows[args[-1]]])
        if args[:2] in (('docker','stop'),('docker','start')):
            row=self.rows[args[-1]];row['State']['Running']=args[1]=='start'
            if args[1]=='start':row['State']['StartedAt']='resumed'
            if self.fail_after==args[1]:raise ServiceStateError('injected lost reply')
            return args[-1]
        raise AssertionError('Unexpected destructive or recreate command')


def test_quiesce_resume_uses_exact_ids_and_preserves_gateway_and_inactive_services():
    docker=Docker(container('api'),container('vpn','b'*64),container('ui','c'*64),container('vps','d'*64,False))
    service=DockerServices(PROJECT,docker);snapshot=service.capture()
    assert len(snapshot['writers'])==1 and len(snapshot['preserved'])==2 and len(snapshot['inactive'])==1
    api=snapshot['writers'][0];service.stop(api);service.stop(api);service.check_preserved(snapshot['preserved'])
    service.resume(api);service.resume(api);service.check_preserved(snapshot['preserved'])
    assert [c for c in docker.calls if c[1] in ('stop','start')]==[('docker','stop','--time','-1','a'*64),('docker','start','a'*64)]
    for item in snapshot['inactive']+snapshot['preserved']:
        with pytest.raises(ServiceStateError):service.resume(item)
        with pytest.raises(ServiceStateError):service.stop(item)


@pytest.mark.parametrize('operation',['stop','start'])
def test_lost_reply_is_reconciled_without_replaying_mutation(operation):
    docker=Docker(container('api'));service=DockerServices(PROJECT,docker);item=service.capture()['writers'][0]
    if operation=='start':service.stop(item)
    docker.fail_after=operation
    service.stop(item) if operation=='stop' else service.resume(item)
    assert sum(c[1]==operation for c in docker.calls)==1


@pytest.mark.parametrize('field',['image','env','mount','command','project','paused','removed'])
def test_changed_container_cannot_be_stopped_or_restarted(field):
    docker=Docker(container('api'));service=DockerServices(PROJECT,docker);item=service.capture()['writers'][0];row=docker.rows['a'*64]
    if field=='image':row['Image']='sha256:'+'2'*64
    elif field=='env':row['Config']['Env']=['DATABASE_URL=changed']
    elif field=='mount':row['Mounts']=[]
    elif field=='command':row['Config']['Cmd']=['different']
    elif field=='project':row['Config']['Labels']['com.docker.compose.project']='other'
    elif field=='paused':row['State']['Paused']=True
    else:docker.rows.clear();docker.rows['b'*64]=container('api','b'*64)
    before=len(docker.calls)
    with pytest.raises(ServiceStateError):service.stop(item)
    with pytest.raises(ServiceStateError):service.resume(item)
    assert all(c[1] not in ('stop','start') for c in docker.calls[before:])


@pytest.mark.parametrize('unknown',['role','command','restart-policy'])
def test_unknown_running_control_service_blocks_preparation(unknown):
    row=container('api')
    if unknown=='role':row['Config']['Labels']['com.docker.compose.service']='new-writer'
    elif unknown=='command':row['Config']['Cmd']=['unreviewed']
    else:row['HostConfig']['RestartPolicy']['Name']='always'
    with pytest.raises(ServiceStateError):DockerServices(PROJECT,Docker(row)).capture()


def test_preserved_gateway_restart_is_detected():
    docker=Docker(container('vpn'));service=DockerServices(PROJECT,docker);items=service.capture()['preserved']
    docker.rows['a'*64]['State']['StartedAt']='unexpected-restart'
    with pytest.raises(ServiceStateError):service.check_preserved(items)


def test_busy_writer_stop_timeout_never_forces_kill_or_restarts_it():
    docker = Docker(container('api'))
    service = DockerServices(PROJECT, docker)
    item = service.capture()['writers'][0]
    calls = []

    def pending(*args):
        calls.append(args)
        if args[:2] == ('docker', 'stop'):
            raise ServiceStateError('Docker stop is still waiting for the worker')
        return docker(*args)

    service.runner = pending
    with pytest.raises(ServiceStateError):
        service.stop(item)
    assert docker.rows['a' * 64]['State']['Running']
    assert [c for c in calls if c[1] != 'inspect'] == [('docker', 'stop', '--time', '-1', 'a' * 64)]


def test_same_container_with_new_process_requires_a_fresh_drain_snapshot():
    docker = Docker(container('api'))
    service = DockerServices(PROJECT, docker)
    item = service.capture()['writers'][0]
    docker.rows['a' * 64]['State']['StartedAt'] = 'external-restart'
    with pytest.raises(ServiceStateError, match='restarted'):
        service.stop(item)
    assert not any(c[1] == 'stop' for c in docker.calls)


def test_effective_mount_order_does_not_invalidate_an_unchanged_container():
    row = container('api')
    row['Mounts'].append({'Source': '/fixture/registry', 'Destination': '/registry'})
    docker = Docker(row)
    service = DockerServices(PROJECT, docker)
    item = service.capture()['writers'][0]
    row['Mounts'].reverse()
    assert service.stop(item)['stopped']
