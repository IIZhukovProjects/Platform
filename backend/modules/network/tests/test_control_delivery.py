import ast
import base64
import hashlib
import json
import subprocess
import time

import httpx
import pytest
from sqlalchemy import select,update,delete
from fastapi.testclient import TestClient

from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps import repository
from platform_backend.modules.vps.control_routes import configure_pool,routes
from platform_backend.modules.vps.control_delivery import ControlDelivery,deliveries
from platform_backend.modules.vps.state_repository import agents
from platform_backend.modules.secrets.repository import versions as secret_versions
from platform_backend.infrastructure.execution import ReceiptWaitExpired
from .test_egress_discovery import system,ADMIN
from .test_agent_control_routes import seed

CONTROL=Principal('service:control',True)


def setup(system):
    seed(system)
    pool=configure_pool(system.store,ADMIN,'de',{'gatewayVpsIds':['ru1']},0)
    service=ControlDelivery(system.store,system.service.secrets)
    return service,pool['routes'][0]['id']


def test_paired_secret_is_encrypted_and_never_in_queue_or_public_state(system):
    service,route=setup(system)
    issued=service.issue(CONTROL,'de',route,{},0,'first')
    assert len(issued['operations'])==2 and issued['revision']==1
    payloads=[service.authorize_job(system.store.get_job(op['operationId']),read_key=True) for op in issued['operations']]
    key=payloads[0]['key'];assert len(key)==64 and payloads[1]['key']==key
    assert {p['peerAddress'] for p in payloads}=={'192.0.2.1','192.0.2.3'}
    with system.store.engine.connect() as connection:
        row=connection.execute(select(deliveries)).mappings().one()
        assert key not in json.dumps(dict(row))
        assert key not in ''.join(connection.execute(select(secret_versions.c.ciphertext)).scalars())
    for op in issued['operations']:
        job=system.store.get_job(op['operationId'])
        assert set(json.loads(job['input']))=={'routeId','revision','nodeId'} and key not in json.dumps(job)
    assert key not in json.dumps(issued)
    artifact=service.export(ADMIN,'de',route,1,'de')
    assert key not in repr(artifact) and key not in artifact.content.decode()
    program=artifact.content.decode().split("<<'VPN_CONTROL_INSTALLER'\n",1)[1].rsplit('VPN_CONTROL_INSTALLER\n',1)[0]
    parsed=ast.parse(program)
    payload=next(n.value.value for n in parsed.body if isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name) and n.targets[0].id=='payload')
    assert json.loads(base64.b64decode(payload))==payloads[0]
    assert subprocess.run(['sh','-n'],input=artifact.content,capture_output=True).returncode==0


def test_renew_rotate_idempotency_and_stale_jobs_are_fenced(system):
    service,route=setup(system)
    one=service.issue(CONTROL,'de',route,{},0,'a');job=system.store.get_job(one['operations'][0]['operationId'])
    first=service.authorize_job(job,read_key=True)
    assert service.issue(CONTROL,'de',route,{},0,'a')==one
    with pytest.raises(DomainError,match='another'):service.issue(CONTROL,'de',route,{'ttlSeconds':100},0,'a')
    with pytest.raises(DomainError,match='revision changed'):service.issue(CONTROL,'de',route,{},0,'b')
    two=service.issue(CONTROL,'de',route,{},1,'b')
    second=service.authorize_job(system.store.get_job(two['operations'][0]['operationId']),read_key=True)
    assert second['key']==first['key'] and second['incarnation']==first['incarnation']
    with pytest.raises(DomainError,match='superseded'):service.authorize_job(job)
    three=service.issue(CONTROL,'de',route,{'rotateKey':True},2,'c')
    third=service.authorize_job(system.store.get_job(three['operations'][0]['operationId']),read_key=True)
    assert third['incarnation']==2 and third['key']!=first['key']


def test_pool_removal_atomically_queues_withdrawals_and_preserves_export_after_revocation(system):
    service,route=setup(system);one=service.issue(CONTROL,'de',route,{},0,'a')
    configure_pool(system.store,CONTROL,'de',{'gatewayVpsIds':[]},1)
    withdrawn=service.get(ADMIN,'de',route)
    assert withdrawn['revision']==2 and not withdrawn['active'] and len(withdrawn['operations'])==2
    with system.store.engine.begin() as connection:connection.execute(update(agents).where(agents.c.host_id=='de').values(status='revoked'))
    for op in withdrawn['operations']:
        payload=service.authorize_job(system.store.get_job(op['operationId']),read_key=True)
        assert payload['active'] is False and payload['key'] is None
    assert service.export(ADMIN,'de',route,2,'de').node_id=='de'
    with pytest.raises(DomainError):service.export(ADMIN,'de',route,1,'de')
    # The shared dispatcher still blocks native mutations through a revoked agent.
    from platform_vps_worker.dispatch import create_dispatcher
    job=system.store.get_job(withdrawn['operations'][0]['operationId'])
    with pytest.raises(ValueError,match='revoked'):create_dispatcher(None).execute(system.store,job)


@pytest.mark.parametrize('change',['peer','pin','revocation','archive','rebind'])
def test_dispatch_rechecks_current_peer_enrollment_and_secret_authority(system,change):
    service,route=setup(system);issued=service.issue(CONTROL,'de',route,{},0,'a');job=system.store.get_job(issued['operations'][0]['operationId'])
    if change in ('peer','pin'):
        host=system.store.host('de');public=json.loads(host['public']);public['sshHost' if change=='peer' else 'hostKeyFingerprint']='192.0.2.99' if change=='peer' else 'SHA256:changed'
        system.store.save_host('de',public=json.dumps(public))
    elif change=='revocation':
        with system.store.engine.begin() as c:c.execute(update(agents).where(agents.c.host_id=='de').values(desired_status='revoked'))
    else:
        from platform_backend.modules.secrets.repository import SecretRecords
        with system.store.engine.begin() as c:
            row=c.execute(select(deliveries)).mappings().one();records=SecretRecords(c);secret=records.one(row['secret_id'])
            if change=='archive':secret=secret.model_copy(update={'status':'archived'})
            else:
                from platform_backend.modules.secrets.models import Availability
                secret=secret.model_copy(update={'bindings':[Availability(projectId='project')]})
            records.save(secret)
    with pytest.raises(DomainError):service.authorize_job(job,read_key=True)


def test_control_delivery_api_is_privileged_revisioned_and_private(system):
    from platform_backend.app import create_app
    service,route=setup(system)
    app=create_app(system.store,'control-delivery-api-token')
    with TestClient(app,client=('127.0.0.1',50000),headers={'Authorization':'Bearer control-delivery-api-token'}) as http:
        base='/api/v1/vps/de/agent/control-routes/'+route
        assert http.get(base+'/delivery').json()['revision']==0
        response=http.post(base+'/deliveries',json={},headers={'If-Match':'"0"','Idempotency-Key':'api-one'})
        assert response.status_code==202,response.text
        assert len(response.json()['operations'])==2 and response.headers['Cache-Control']=='no-store'
        assert http.post(base+'/deliveries',json={},headers={'If-Match':'"0"','Idempotency-Key':'api-two'}).status_code==412
        artifact=http.get(base+'/installers/ru1?revision=1')
        assert artifact.status_code==200 and artifact.headers['X-Artifact-SHA256']==hashlib.sha256(artifact.content).hexdigest()
        assert artifact.headers['Cache-Control']=='no-store' and artifact.headers['X-Content-Type-Options']=='nosniff'
        assert http.get(base+'/installers/nl?revision=1').status_code==403
        assert http.get(base+'/delivery',headers={'Authorization':system.authorization}).status_code==401
        assert http.get(base+'/delivery',headers={'Authorization':''}).status_code==401
    with pytest.raises(DomainError):service.issue(Principal('reader',False),'de',route,{},1,'denied')


def test_control_worker_keeps_immutable_task_id_and_never_replays_unknown_post(system):
    from platform_vps_worker.control import apply_control
    service,route=setup(system);issued=service.issue(CONTROL,'de',route,{},0,'a');job=system.store.get_job(issued['operations'][0]['operationId'])
    posts=[];closed=[]
    class Agent:
        def request(self,method,path,body=None):
            if path.endswith('capabilities'):return {'version':1,'features':['internet-control-v1']}
            if method=='GET':
                error=RuntimeError();error.status_code=404;raise error
            posts.append(body)
            raise httpx.ReadTimeout('acknowledgement lost')
        def close(self):closed.append(True)
    for _ in range(2):
        with pytest.raises(ReceiptWaitExpired):apply_control(system.store,job,service=service,client_factory=lambda _:Agent())
    assert len(posts)==2 and posts[0]==posts[1] and len(closed)==2
    assert posts[0]['action']=='internet-control' and posts[0]['fence']==1
    # Both explicit executions use the same durable native ID; no per-call POST retry.
    request=json.loads(posts[0]['payload'])
    receipt={key:request[key] for key in ('nodeId','routeId','revision','incarnation','active','expiresAt')};receipt['status']='configured'
    class Existing(Agent):
        def request(self,method,path,body=None):
            if path.endswith('capabilities'):return {'version':1,'features':['internet-control-v1']}
            assert method=='GET'
            return {'status':'succeeded','result':receipt}
    assert apply_control(system.store,job,service=service,client_factory=lambda _:Existing())=={'receipt':receipt}


@pytest.mark.parametrize('lost_receipt',[False,True])
def test_worker_requeues_current_control_but_not_expired_authority(system,monkeypatch,lost_receipt):
    from platform_backend.infrastructure.vps.endpoints import AgentControlUnavailable
    from platform_vps_worker import worker,control
    service,route=setup(system)
    issued=service.issue(CONTROL,'de',route,{},0,'retry-live')
    monkeypatch.setattr(control,'service_for_store',lambda store:service)
    monkeypatch.setattr(worker.state,'ensure_agent',lambda *args:None)
    error=ReceiptWaitExpired('lost native reply') if lost_receipt else AgentControlUnavailable('hop down')
    def unavailable(*args):raise error
    monkeypatch.setattr(worker,'run_job',unavailable)
    job=system.store.claim('first',lane='control')
    original=system.store.get_job(job['id'])
    assert worker._execute(system.store,job,None)
    retried=system.store.get_job(job['id'])
    assert retried['status']=='queued' and retried['owner'] is None
    assert retried['input']==original['input'] and retried['input_hash']==original['input_hash']
    assert time.time()<retried['lease_until']<issued['expiresAt']
    # The other endpoint's queued command has the same expiring authority.
    service.clock=lambda:issued['expiresAt']+1
    expired=system.store.claim('second',lane='control')
    assert worker._execute(system.store,expired,None)
    assert system.store.get_job(expired['id'])['status']=='needs_attention'
    assert service.get(CONTROL,'de',route)['expiresAt']==issued['expiresAt']


def test_schema32_upgrade_retains_control_owners(system):
    from platform_backend.modules.vps.schema import initialize,versions
    service,route=setup(system)
    with system.store.engine.connect() as c:before=[dict(r) for r in c.execute(select(routes)).mappings()]
    with system.store.engine.begin() as c:
        deliveries.drop(c);c.execute(delete(versions).where(versions.c.version==33))
    initialize(system.store.engine)
    with system.store.engine.connect() as c:
        assert [dict(r) for r in c.execute(select(routes)).mappings()]==before
        assert c.scalar(select(versions.c.version).where(versions.c.version==33))==33
        assert c.execute(select(deliveries)).all()==[]



def test_interactive_owner_session_is_rechecked_before_every_control_send(system):
    from sqlalchemy import insert
    from platform_backend.modules.identity.repository import users,sessions
    from platform_vps_worker.control import apply_control
    service,route=setup(system);now=time.time()
    with system.store.engine.begin() as c:
        c.execute(insert(users).values(id='control-owner',name='Owner',status='active',is_admin=True,created_at=now,revision=1))
        c.execute(insert(sessions).values(id='control-session',user_id='control-owner',token_hash='unused-control-session-hash',csrf='test-csrf',created_at=now,expires_at=now+3600,last_seen_at=now,revoked=False))
    actor=Principal('control-owner',True,session_id='control-session')
    issued=service.issue(actor,'de',route,{},0,'owned');job=system.store.get_job(issued['operations'][0]['operationId']);calls=[];closed=[]
    class Agent:
        def request(self,method,path,body=None):
            calls.append(path)
            assert path=='/v1/data/capabilities'
            with system.store.engine.begin() as c:c.execute(update(sessions).where(sessions.c.id=='control-session').values(revoked=True))
            return {'version':1,'features':['internet-control-v1']}
        def close(self):closed.append(True)
    with pytest.raises(DomainError,match='session'):
        apply_control(system.store,job,service=service,client_factory=lambda _:Agent())
    assert calls==['/v1/data/capabilities'] and closed



def confirm_control_jobs(system,service,issued):
    for op in issued['operations']:
        job=system.store.get_job(op['operationId']);payload=service.authorize_job(job)
        receipt={key:payload[key] for key in ('nodeId','routeId','revision','incarnation','active','expiresAt')};receipt['status']='configured'
        with system.store.engine.begin() as c:
            c.execute(update(repository.jobs).where(repository.jobs.c.id==op['operationId']).values(status='succeeded',result=json.dumps({'receipt':receipt})))


def test_automatic_renewal_requires_both_receipts_and_keeps_key_and_incarnation(system):
    service,route=setup(system);clock=[time.time()];service.clock=lambda:clock[0]
    issued=service.issue(CONTROL,'de',route,{'ttlSeconds':90},0,'a')
    original=service.authorize_job(system.store.get_job(issued['operations'][0]['operationId']),read_key=True)
    clock[0]+=65
    assert service.renew_due()=={'issued':0,'blocked':1}
    confirm_control_jobs(system,service,issued)
    assert service.renew_due()=={'issued':1,'blocked':0}
    newer=service.get(ADMIN,'de',route)
    assert newer['revision']==2 and newer['expiresAt']>issued['expiresAt'] and newer['autoRenew']
    for op in newer['operations']:
        job=system.store.get_job(op['operationId']);assert job['actor_user_id'] is None
        payload=service.authorize_job(job,read_key=True)
        assert payload['key']==original['key'] and payload['incarnation']==original['incarnation']
    assert service.renew_due()=={'issued':0,'blocked':0}
    from platform_vps_worker.dispatch import create_dispatcher
    assert create_dispatcher(None).definitions['agent.control.apply'].check_access


@pytest.mark.parametrize('cause',['expired','pin','secret','agent','bad-receipt','unfinished'])
def test_automatic_renewal_never_revives_expired_or_withdrawn_authority(system,cause):
    service,route=setup(system);clock=[time.time()];service.clock=lambda:clock[0]
    issued=service.issue(CONTROL,'de',route,{'ttlSeconds':90},0,'a');confirm_control_jobs(system,service,issued)
    clock[0]+=95 if cause=='expired' else 65
    with system.store.engine.begin() as c:
        if cause=='agent':c.execute(update(agents).where(agents.c.host_id=='de').values(status='revoked'))
        elif cause=='pin':
            host=system.store.host('de');public=json.loads(host['public']);public['hostKeyFingerprint']='SHA256:changed'
            c.execute(update(repository.hosts).where(repository.hosts.c.id=='de').values(public=json.dumps(public)))
        elif cause=='secret':
            from platform_backend.modules.secrets.repository import SecretRecords
            row=c.execute(select(deliveries)).mappings().one();records=SecretRecords(c);secret=records.one(row['secret_id']);records.save(secret.model_copy(update={'status':'archived'}))
        elif cause=='bad-receipt':c.execute(update(repository.jobs).where(repository.jobs.c.id==issued['operations'][0]['operationId']).values(result=json.dumps({'receipt':{'status':'configured'}})))
        elif cause=='unfinished':c.execute(update(repository.jobs).where(repository.jobs.c.id==issued['operations'][0]['operationId']).values(status='needs_attention'))
    assert service.renew_due()=={'issued':0,'blocked':1}
    assert service.get(ADMIN,'de',route)['revision']==1


def test_auto_renew_off_and_removed_pool_never_schedule_new_active_leases(system):
    service,route=setup(system);clock=[time.time()];service.clock=lambda:clock[0]
    issued=service.issue(CONTROL,'de',route,{'ttlSeconds':90,'autoRenew':False},0,'a');confirm_control_jobs(system,service,issued)
    clock[0]+=65
    assert service.renew_due()=={'issued':0,'blocked':0}
    configure_pool(system.store,CONTROL,'de',{'gatewayVpsIds':[]},1)
    assert service.renew_due()=={'issued':0,'blocked':0}
    assert not service.get(ADMIN,'de',route)['active']


def test_two_maintenance_replicas_only_create_one_paired_renewal(system):
    from concurrent.futures import ThreadPoolExecutor
    service,route=setup(system);clock=[time.time()];service.clock=lambda:clock[0]
    issued=service.issue(CONTROL,'de',route,{'ttlSeconds':90},0,'a');confirm_control_jobs(system,service,issued);clock[0]+=65
    replica=ControlDelivery(system.store,system.service.secrets,clock=service.clock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda s:s.renew_due(),[service,replica]))
    assert sum(r['issued'] for r in results)==1
    with system.store.engine.connect() as c:
        assert len(c.execute(select(deliveries)).all())==2
