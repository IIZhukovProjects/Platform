"""Paired immutable data jobs, no secret queue payloads, guarded ACK and fresh probes."""
from copy import deepcopy
import json
import time
import httpx
import pytest
from sqlalchemy import select,update,delete,insert,func
from fastapi.testclient import TestClient
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import guarded,LeaseLost,ReceiptWaitExpired
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.identity.repository import users,sessions
from platform_backend.modules.network.transport_delivery import TransportDelivery,batches,probes,KIND
from platform_backend.modules.network.transport_credentials import deliveries as intents,link_credentials
from platform_backend.modules.network.egress_contracts import InternetConfiguration
from platform_backend.modules.network.egress_repository import Records
from platform_backend.modules.vps import repository
from platform_backend.modules.secrets.repository import secrets as secrets_table,SecretRecords
from platform_vps_worker.transport import dispatch_transport
from .test_transport_credentials import system,broker
from .test_egress_discovery import ADMIN

CONTROL=Principal('service:control',True)


def setup(system,clock=None):
    _,allocations=broker(system)
    service=TransportDelivery(system.store,system.service.secrets,clock=(lambda:clock[0]) if clock else time.time)
    return service,allocations['ru1','de']


def jobs(system,issued,probe=False):
    operations=issued['probe']['operations'] if probe else issued['operations']
    return [system.store.get_job(o['operationId']) for o in operations]


class Missing(Exception):status_code=404


class Native:
    def __init__(self,service,*,unknown_post=False,after=None):
        self.service=service;self.tasks={};self.calls=[];self.posts=[];self.closed=[]
        self.unknown_post=unknown_post;self.after=after
    def factory(self,node):
        parent=self
        class Client:
            def request(self,method,path,body=None):
                parent.calls.append((node,method,path))
                if path.endswith('/capabilities'):
                    if parent.after:parent.after('capability',node)
                    return {'version':1,'features':['internet-transport-v1']}
                if method=='POST' and (node,body['taskId']) in parent.tasks:
                    prior=next(v for v in parent.posts if v['taskId']==body['taskId'])
                    assert prior==body # Native DataRuntime checks the immutable digest.
                    parent.posts.append(deepcopy(body))
                    if parent.after:parent.after('receipt',node)
                    return deepcopy(parent.tasks[node,body['taskId']])
                if method=='POST':
                    parent.posts.append(deepcopy(body));command=json.loads(body['payload'])
                    authority=command.get('enrollment') or command['grant'];operation=command['operation']
                    result={key:authority[key] for key in ('nodeId','generation','revision','sequence','expiresAt')}
                    result.update(linkId=authority['allocation']['id'],status={'configure':'configured','inspect':'transport-healthy','withdraw':'denied'}[operation])
                    if operation=='inspect':result.update(checkedAt=parent.service.clock(),protocols=['icmp4','icmp6'])
                    value={'taskId':body['taskId'],'status':'succeeded','result':result};parent.tasks[(node,body['taskId'])]=value
                    if parent.unknown_post:
                        parent.unknown_post=False;raise httpx.ReadTimeout('lost native response')
                else:
                    value=parent.tasks.get((node,path.rsplit('/',1)[-1]))
                    if value is None:raise Missing()
                if parent.after:parent.after('receipt',node)
                return deepcopy(value)
            def close(self):parent.closed.append(node)
        return Client()


def apply_all(system,service,issued,native,probe=False):
    return [dispatch_transport(system.store,job,service=service,client_factory=native.factory,pause=lambda _:None)
            for job in jobs(system,issued,probe)]


def test_atomic_pair_idempotency_scope_and_no_plaintext_in_queue_or_public_state(system):
    service,a=setup(system);one=service.issue(CONTROL,a['id'],1,0,'one')
    assert len(one['operations'])==2 and not one['confirmed'] and one['healthyUntil'] is None
    assert service.issue(CONTROL,a['id'],1,0,'one')==one
    with pytest.raises(DomainError,match='another'):service.issue(CONTROL,a['id'],1,0,'one',ttl=120)
    with pytest.raises(DomainError):service.issue(CONTROL,a['id'],1,0,'other')
    native=Native(service);apply_all(system,service,one,native)
    value=service.get(CONTROL,one['id']);assert value['confirmed'] and value['healthyUntil'] is None
    for body in native.posts:
        assert body['action']=='internet-transport' and body['fence']==1
        private=json.loads(body['payload'])['enrollment'];assert private['nodeId'] in ('ru1','de')
        assert not (private['clientPrivateKey'] and private['hostPrivateKey'])
        for job in jobs(system,one):
            assert set(json.loads(job['input']))=={'batchId','nodeId','probeId'}
            assert private['carrierKey'] not in json.dumps(job)
        import sqlite3
        connection=sqlite3.connect(system.store.engine.url.database)
        try:dump='\n'.join(connection.iterdump())
        finally:connection.close()
        for key in ('carrierKey','clientPrivateKey','hostPrivateKey'):
            if private[key]:assert private[key] not in dump and private[key] not in json.dumps(value)
    forged=jobs(system,one)[0];forged={**forged,'host_id':'nl'}
    with pytest.raises(DomainError):service.authorize_job(forged)
    from platform_vps_worker.dispatch import create_dispatcher
    assert create_dispatcher(None).definitions[KIND].check_access


def test_unknown_post_is_read_before_replay_without_revealing_keys_again(system,monkeypatch):
    service,a=setup(system);issued=service.issue(CONTROL,a['id'],1,0,'one');job=jobs(system,issued)[0]
    reads=[];original=service.credentials.key
    def key(*args,**kw):
        if kw.get('read'):reads.append(args[1])
        return original(*args,**kw)
    monkeypatch.setattr(service.credentials,'key',key)
    native=Native(service,unknown_post=True)
    with pytest.raises(ReceiptWaitExpired):dispatch_transport(system.store,job,service=service,client_factory=native.factory)
    count=len(reads);assert count==2 and len(native.posts)==1
    result=dispatch_transport(system.store,job,service=service,client_factory=native.factory)
    assert result['receipt']['status']=='configured' and len(native.posts)==1 and len(reads)==count


def test_health_needs_both_current_receipts_and_cannot_be_extended_by_retry(system):
    clock=[time.time()];service,a=setup(system,clock);issued=service.issue(CONTROL,a['id'],1,0,'one');native=Native(service)
    with pytest.raises(DomainError,match='Both'):service.probe(CONTROL,issued['id'],'early')
    apply_all(system,service,issued,native)
    round1=service.probe(CONTROL,issued['id'],'probe-one');assert service.probe(CONTROL,issued['id'],'probe-one')==round1
    first=jobs(system,round1,True)[0];dispatch_transport(system.store,first,service=service,client_factory=native.factory)
    assert service.get(CONTROL,issued['id'])['healthyUntil'] is None
    second=jobs(system,round1,True)[1];dispatch_transport(system.store,second,service=service,client_factory=native.factory)
    before=service.get(CONTROL,issued['id'])['healthyUntil'];assert before and before<=clock[0]+30
    clock[0]+=10;dispatch_transport(system.store,second,service=service,client_factory=native.factory)
    assert service.get(CONTROL,issued['id'])['healthyUntil']==before
    clock[0]+=21;assert service.get(CONTROL,issued['id'])['healthyUntil'] is None
    service.authorize_job(first) # Execution window remains open; old evidence is stale.
    with pytest.raises(DomainError,match='stale'):dispatch_transport(system.store,first,service=service,client_factory=native.factory)
    # A fresh round has new immutable task IDs even with a fixed test clock.
    round2=service.probe(CONTROL,issued['id'],'probe-two');round3=service.probe(CONTROL,issued['id'],'probe-three')
    assert round2['probe']['id']!=round3['probe']['id']
    # The immediate predecessor can finish while its successor is pending.
    assert service.authorize_job(jobs(system,round2,True)[0]).operation=='inspect'
    apply_all(system,service,round3,native,True);assert service.get(CONTROL,issued['id'])['healthyUntil']
    with pytest.raises(DomainError,match='superseded'):service.authorize_job(jobs(system,round2,True)[0])
    renewed=service.issue(CONTROL,a['id'],1,1,'renewed')
    assert renewed['sequence']==2 and service.get(CONTROL,issued['id'])['healthyUntil'] is None


def test_withdrawal_supersedes_pending_positive_and_does_not_need_transport_secrets(system):
    service,a=setup(system);issued=service.issue(CONTROL,a['id'],1,0,'one');old=jobs(system,issued)[0]
    with system.store.engine.begin() as connection:
        refs=connection.execute(select(link_credentials)).mappings().one()
        secret=SecretRecords(connection).one(refs['carrier_id']).model_copy(update={'status':'archived'})
        connection.execute(update(secrets_table).where(secrets_table.c.id==refs['carrier_id']).values(payload=secret.model_dump_json()))
    withdrawn=service.issue(CONTROL,a['id'],1,1,'deny',operation='withdraw')
    assert withdrawn['sequence']==2 and withdrawn['operation']=='withdraw'
    with pytest.raises(DomainError):service.authorize_job(old)
    native=Native(service);apply_all(system,service,withdrawn,native)
    assert service.get(CONTROL,withdrawn['id'])['confirmed']
    assert all(set(json.loads(p['payload']))=={'operation','grant'} for p in native.posts)
    with pytest.raises(DomainError):service.issue(CONTROL,a['id'],1,2,'invalid-resurrect')


def test_topology_retirement_withdraws_last_owned_incarnation_and_allows_new_one(system):
    service,a=setup(system);issued=service.issue(CONTROL,a['id'],1,0,'one')
    raw=InternetConfiguration.model_validate(system.config).model_dump(mode='json');raw['topology']['pools'][0]['exits']=['nl']
    system.service.configure(ADMIN,raw,1,'retire-de')
    with system.store.engine.connect() as connection:
        record=connection.execute(select(batches).where(batches.c.operation=='withdraw')).mappings().one()
    withdrawn=service.get(CONTROL,record['id'])
    assert withdrawn['sequence']==2
    with pytest.raises(DomainError):service.authorize_job(jobs(system,issued)[0])
    native=Native(service);apply_all(system,service,withdrawn,native)
    assert all(json.loads(p['payload'])['grant']['allocation']['active'] for p in native.posts)
    system.service.configure(ADMIN,system.config,2,'reactivate-de')
    fresh=service.issue(CONTROL,a['id'],2,2,'new-incarnation');assert fresh['incarnation']==2 and fresh['sequence']==3


def test_revoked_peer_does_not_block_healthy_endpoint_denial_but_each_target_guard_remains(system):
    service,a=setup(system);service.issue(CONTROL,a['id'],1,0,'one')
    repository.update_agent(system.store,'de',desired_status='revoked')
    withdrawn=service.issue(CONTROL,a['id'],1,1,'withdraw',operation='withdraw');native=Native(service)
    for job in jobs(system,withdrawn):
        if job['host_id']=='de':
            with pytest.raises(DomainError,match='revoked'):dispatch_transport(system.store,job,service=service,client_factory=native.factory)
        else:assert dispatch_transport(system.store,job,service=service,client_factory=native.factory)['receipt']['status']=='denied'
    assert all(node=='ru1' for node,_,_ in native.calls)


def test_owner_logout_after_capability_blocks_next_request_and_final_ack(system):
    service,a=setup(system);now=time.time()
    with system.store.engine.begin() as connection:
        connection.execute(insert(users).values(id='transport-owner',name='Owner',status='active',is_admin=True,created_at=now,revision=1))
        connection.execute(insert(sessions).values(id='transport-session',user_id='transport-owner',token_hash='transport-session-hash',csrf='test',created_at=now,expires_at=now+3600,last_seen_at=now,revoked=False))
    actor=Principal('transport-owner',True,session_id='transport-session');issued=service.issue(actor,a['id'],1,0,'owner')
    def after(stage,node):
        if stage=='capability':
            with system.store.engine.begin() as connection:connection.execute(update(sessions).where(sessions.c.id=='transport-session').values(revoked=True))
    native=Native(service,after=after)
    with pytest.raises(DomainError,match='session'):dispatch_transport(system.store,jobs(system,issued)[0],service=service,client_factory=native.factory)
    assert len(native.calls)==1 and not native.posts and native.closed
    with system.store.engine.connect() as connection:assert connection.scalar(select(batches.c.acks))=='{}'


def test_final_ack_checks_worker_lease_inside_transaction(system):
    service,a=setup(system);issued=service.issue(CONTROL,a['id'],1,0,'one');native=Native(service)
    class LostAtCommit:
        armed=False
        def check(self,connection=None):
            if self.armed and connection is not None:raise LeaseLost('lost before ACK')
    guard=LostAtCommit()
    native.after=lambda stage,node:setattr(guard,'armed',True) if stage=='receipt' else None
    with guarded(guard):
        with pytest.raises(LeaseLost):dispatch_transport(system.store,jobs(system,issued)[0],service=service,client_factory=native.factory)
    with system.store.engine.connect() as connection:assert connection.scalar(select(batches.c.acks))=='{}'
    assert len(native.posts)==1
    dispatch_transport(system.store,jobs(system,issued)[0],service=service,client_factory=native.factory)
    assert len(native.posts)==1


def test_api_is_privileged_revisioned_idempotent_and_does_not_export_keys(system):
    service,a=setup(system)
    from platform_backend.app import create_app
    app=create_app(system.store,'transport-api-control-token')
    with TestClient(app,client=('127.0.0.1',50000),headers={'Authorization':'Bearer transport-api-control-token'}) as http:
        base='/api/v1/network/internet/transport-links/'+a['id']
        body={'expectedIncarnation':1,'ttlSeconds':600}
        one=http.post(base+'/deliveries',json=body,headers={'If-Match':'0','Idempotency-Key':'api-one'})
        assert one.status_code==202,one.text
        assert one.headers['cache-control']=='no-store' and len(one.json()['operations'])==2 and 'PRIVATE' not in one.text
        assert http.post(base+'/deliveries',json=body,headers={'If-Match':'0','Idempotency-Key':'api-one'}).json()==one.json()
        assert http.post(base+'/deliveries',json=body,headers={'If-Match':'0','Idempotency-Key':'api-two'}).status_code==412
        status='/api/v1/network/internet/transport-deliveries/'+one.json()['id']
        assert http.get(status).status_code==200
        assert http.post(status+'/probes',headers={'Idempotency-Key':'too-early'}).status_code==409
        withdrawn=http.post(base+'/withdrawals',json={'expectedIncarnation':1},headers={'If-Match':'1','Idempotency-Key':'api-deny'})
        assert withdrawn.status_code==202 and withdrawn.json()['operation']=='withdraw'
        assert http.post(base+'/deliveries',json={**body,'command':'sh'},headers={'If-Match':'2','Idempotency-Key':'bad-field'}).status_code==422
    with TestClient(app,client=('127.0.0.1',50000)) as anonymous:assert anonymous.get(status).status_code==401


def test_schema35_upgrade_preserves_credentials_and_jobs(system):
    service,a=setup(system);issued=service.issue(CONTROL,a['id'],1,0,'one')
    from platform_backend.modules.vps.schema import initialize,versions
    with system.store.engine.begin() as connection:
        old_intents=[tuple(r) for r in connection.execute(select(intents))]
        old_jobs=[tuple(r) for r in connection.execute(select(repository.jobs))]
        probes.drop(connection);batches.drop(connection)
        connection.execute(delete(versions).where(versions.c.version==35))
    initialize(system.store.engine);initialize(system.store.engine)
    with system.store.engine.connect() as connection:
        assert old_intents==[tuple(r) for r in connection.execute(select(intents))]
        assert old_jobs==[tuple(r) for r in connection.execute(select(repository.jobs))]
        assert connection.scalar(select(func.max(versions.c.version)))==38
        assert connection.execute(select(batches)).all()==[]


@pytest.mark.parametrize('missing',['network.internet.manage','vps.agent.manage','vps.prepare'])
def test_provision_requires_all_three_platform_permissions_before_any_secret_or_queue_write(system,missing):
    service,a=setup(system)
    allowed=tuple(p for p in ('network.internet.manage','vps.agent.manage','vps.prepare') if p!=missing)
    actor=Principal('limited',False,grants=(('platform',None,allowed),))
    with system.store.engine.connect() as connection:
        before_jobs=connection.scalar(select(func.count()).select_from(repository.jobs))
        before_secrets=connection.scalar(select(func.count()).select_from(secrets_table))
    with pytest.raises(DomainError,match='Permission denied'):service.issue(actor,a['id'],1,0,'limited')
    with system.store.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(repository.jobs))==before_jobs
        assert connection.scalar(select(func.count()).select_from(secrets_table))==before_secrets


def test_withdrawal_before_first_configure_is_public_only_and_cannot_be_read_as_positive(system):
    service,a=setup(system)
    with system.store.engine.connect() as connection:before=connection.scalar(select(func.count()).select_from(secrets_table))
    issued=service.issue(CONTROL,a['id'],1,0,'deny-first',operation='withdraw')
    with system.store.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(secrets_table))==before
        credential_id=connection.scalar(select(batches.c.credential_id).where(batches.c.id==issued['id']))
    with pytest.raises(DomainError,match='withdrawn'):service.credentials.for_node(CONTROL,credential_id,'ru1')
    native=Native(service);apply_all(system,service,issued,native)
    assert all('grant' in json.loads(p['payload']) and 'enrollment' not in json.loads(p['payload']) for p in native.posts)


def test_config_retirement_is_durable_after_editor_logout_and_cannot_create_new_positive_authority(system):
    service,a=setup(system);service.issue(CONTROL,a['id'],1,0,'one');now=time.time()
    with system.store.engine.begin() as connection:
        connection.execute(insert(users).values(id='retiring-editor',name='Editor',status='active',is_admin=True,created_at=now,revision=1))
        connection.execute(insert(sessions).values(id='editor-session',user_id='retiring-editor',token_hash='editor-session-hash',csrf='test',created_at=now,expires_at=now+3600,last_seen_at=now,revoked=False))
    editor=Principal('retiring-editor',True,session_id='editor-session')
    raw=InternetConfiguration.model_validate(system.config).model_dump(mode='json');raw['topology']['pools'][0]['exits']=['nl']
    result=system.service.configure(editor,raw,1,'durable-retirement')
    assert result['desiredRevision']==2
    with system.store.engine.begin() as connection:
        connection.execute(update(sessions).where(sessions.c.id=='editor-session').values(revoked=True))
        row=connection.execute(select(batches).where(batches.c.operation=='withdraw')).mappings().one()
    withdrawn=service.get(CONTROL,row['id']);native=Native(service);apply_all(system,service,withdrawn,native)
    assert all(json.loads(p['payload'])['operation']=='withdraw' for p in native.posts)
    assert all(job['actor_user_id'] is None for job in jobs(system,withdrawn))
    with pytest.raises(DomainError):service.issue(CONTROL,a['id'],1,2,'still-removed')


@pytest.mark.parametrize('change',['agent','pin','role','receipt'])
def test_authority_change_or_bad_receipt_after_remote_effect_cannot_commit_ack(system,change):
    service,a=setup(system);issued=service.issue(CONTROL,a['id'],1,0,'one');job=jobs(system,issued)[0]
    def after(stage,node):
        if stage!='receipt':return
        if change=='agent':repository.update_agent(system.store,node,desired_status='revoked')
        elif change=='pin':
            host=system.store.host(node);value=json.loads(host['public']);value['hostKeyFingerprint']='SHA256:replacement'
            system.store.save_host(node,public=json.dumps(value))
        elif change=='role':
            host=system.store.host('de');value=json.loads(host['public']);value['labels']['vpn.exit']='false'
            system.store.save_host('de',public=json.dumps(value))
        else:
            for value in native.tasks.values():value['result']['privateKey']='must-not-persist'
    native=Native(service,after=after)
    with pytest.raises(DomainError):dispatch_transport(system.store,job,service=service,client_factory=native.factory)
    with system.store.engine.connect() as connection:assert connection.scalar(select(batches.c.acks))=='{}'
    assert native.closed


def test_expired_positive_intent_cannot_be_refreshed_by_dispatch_or_probe(system):
    clock=[time.time()];service,a=setup(system,clock);issued=service.issue(CONTROL,a['id'],1,0,'one',ttl=60);native=Native(service)
    apply_all(system,service,issued,native);clock[0]+=61
    with pytest.raises(DomainError):dispatch_transport(system.store,jobs(system,issued)[0],service=service,client_factory=native.factory)
    with pytest.raises(DomainError):service.probe(CONTROL,issued['id'],'after-expiry')
    assert len(native.posts)==2


def test_failed_second_enqueue_rolls_back_pair_intent_and_all_new_keys(system,monkeypatch):
    service,a=setup(system)
    from platform_backend.modules.network.transport_credentials import host_credentials
    tables=(repository.jobs,secrets_table,intents,batches,link_credentials,host_credentials)
    with system.store.engine.connect() as connection:before=[connection.scalar(select(func.count()).select_from(t)) for t in tables]
    enqueue=system.store.enqueue
    def fail(host,kind,*args,**kw):
        if kind==KIND and host=='ru1':raise RuntimeError('controlled second enqueue failure')
        return enqueue(host,kind,*args,**kw)
    monkeypatch.setattr(system.store,'enqueue',fail)
    with pytest.raises(RuntimeError,match='controlled second'):service.issue(CONTROL,a['id'],1,0,'atomic-pair')
    with system.store.engine.connect() as connection:assert before==[connection.scalar(select(func.count()).select_from(t)) for t in tables]


def test_latest_probe_receipts_cannot_ack_an_old_checked_time_or_missing_family(system):
    clock=[time.time()];service,a=setup(system,clock);issued=service.issue(CONTROL,a['id'],1,0,'one');native=Native(service)
    apply_all(system,service,issued,native);probe=service.probe(CONTROL,issued['id'],'probe');job=jobs(system,probe,True)[0]
    authority=service.authorize_job(job).authority
    good={key:authority[key] for key in ('nodeId','generation','revision','sequence','expiresAt')}
    good.update(linkId=authority['allocation']['id'],status='transport-healthy',checkedAt=clock[0],protocols=['icmp4','icmp6'])
    for change in ({'checkedAt':clock[0]-31},{'checkedAt':clock[0]+100},{'protocols':['icmp4']},{'sequence':True}):
        with pytest.raises(DomainError):service.acknowledge(job,{**good,**change})
    assert service.get(CONTROL,issued['id'])['healthyUntil'] is None
    with system.store.engine.connect() as connection:assert connection.scalar(select(probes.c.acks))=='{}'


def test_internal_data_credentials_cannot_be_bound_or_referenced_by_applications(system,monkeypatch):
    service,a=setup(system);service.issue(CONTROL,a['id'],1,0,'one')
    from platform_backend.modules.network.transport_credentials import host_credentials
    from platform_backend.modules.secrets.models import Availability
    binding=Availability(projectId='project',applicationId='app',environmentId='prod',serviceId='svc-ai',runtime=True)
    with system.store.engine.connect() as connection:
        row=connection.execute(select(link_credentials)).mappings().one()
        references=[row['carrier_id'],row['client_id'],connection.scalar(select(host_credentials.c.secret_id))]
    for reference in references:
        current=service.secrets.get(ADMIN,reference)
        with pytest.raises(DomainError,match='cannot be bound'):
            service.secrets.update(ADMIN,reference,current.revision,{'bindings':[binding]})
        with pytest.raises(DomainError,match='cannot be used'):
            service.secrets.authorize_reference(ADMIN,reference)
        assert service.secrets.get(ADMIN,reference).bindings==[]
    # Even malformed legacy/import metadata must not expose an internal value through runtime API.
    with system.store.engine.begin() as connection:
        records=SecretRecords(connection);secret=records.one(references[0]);records.save(secret.model_copy(update={'bindings':[binding]}))
    def leak(*args,**kw):raise AssertionError('Internal key reached workload decryption')
    monkeypatch.setattr(service.secrets.storage,'decrypt',leak)
    for read in (False,True):
        with pytest.raises(DomainError,match='Secret not found'):
            service.secrets.reveal_workload(ADMIN,system.workload,references[0],read_value=read)


def test_existing_control_psk_is_protected_from_application_bindings(system):
    service,a=setup(system)
    from platform_backend.modules.network.tests.test_control_delivery import setup as control_setup
    control,route=control_setup(system);issued=control.issue(CONTROL,'de',route,{},0,'control')
    from platform_backend.modules.vps.control_delivery import deliveries as controls
    from platform_backend.modules.secrets.models import Availability
    with system.store.engine.connect() as connection:reference=connection.scalar(select(controls.c.secret_id))
    secret=service.secrets.get(ADMIN,reference)
    with pytest.raises(DomainError,match='cannot be bound'):
        service.secrets.update(ADMIN,reference,secret.revision,{'bindings':[Availability(projectId='project')]})
    # The intended privileged control exporter still uses the encrypted/audited broker path.
    assert len(control.authorize_job(system.store.get_job(issued['operations'][0]['operationId']),read_key=True)['key'])==64


def test_new_owner_generation_refreshes_negative_floor_for_already_retired_link(system):
    service,a=setup(system);service.issue(CONTROL,a['id'],1,0,'one')
    raw=InternetConfiguration.model_validate(system.config).model_dump(mode='json');raw['topology']['pools'][0]['exits']=['nl']
    system.service.configure(ADMIN,raw,1,'retire')
    raw['ownerGeneration']=2;system.service.configure(ADMIN,raw,2,'new-owner')
    with system.store.engine.connect() as connection:
        rows=[dict(r) for r in connection.execute(select(batches).where(batches.c.operation=='withdraw')).mappings()]
    assert len(rows)==2
    views=[service.get(CONTROL,r['id']) for r in rows]
    assert {(r['generation'],r['sequence']) for r in views}=={(1,2),(2,1)}
    stale=next(r for r in views if r['generation']==1)
    with pytest.raises(DomainError):service.authorize_job(jobs(system,stale)[0])
    current=next(r for r in views if r['generation']==2);native=Native(service);apply_all(system,service,current,native)
    assert service.get(CONTROL,current['id'])['confirmed']


def test_periodic_probe_keeps_original_proof_until_expiry_but_new_failure_denies_immediately(system):
    clock=[time.time()];service,a=setup(system,clock);one=service.issue(CONTROL,a['id'],1,0,'one');native=Native(service)
    apply_all(system,service,one,native)
    first=service.probe(CONTROL,one['id'],'first');apply_all(system,service,first,native,True)
    deadline=service.get(CONTROL,one['id'])['healthyUntil'];clock[0]+=10
    second=service.probe(CONTROL,one['id'],'second')
    assert second['probe']['pending'] and second['healthyUntil']==deadline
    dispatch_transport(system.store,jobs(system,second,True)[0],service=service,client_factory=native.factory)
    assert service.get(CONTROL,one['id'])['healthyUntil']==deadline
    clock[0]+=21
    assert service.get(CONTROL,one['id'])['healthyUntil'] is None
    third=service.probe(CONTROL,one['id'],'third');apply_all(system,service,third,native,True)
    assert service.get(CONTROL,one['id'])['healthyUntil']
    fourth=service.probe(CONTROL,one['id'],'fourth')
    with system.store.engine.begin() as connection:
        connection.execute(update(repository.jobs).where(repository.jobs.c.id==jobs(system,fourth,True)[0]['id']).values(status='failed'))
    assert service.get(CONTROL,one['id'])['healthyUntil'] is None



def test_queue_delay_does_not_consume_fresh_measurement_lifetime(system):
    clock=[time.time()];service,a=setup(system,clock);value=service.issue(CONTROL,a['id'],1,0,'queued-config');native=Native(service)
    apply_all(system,service,value,native)
    probe=service.probe(CONTROL,value['id'],'queued-probe');start=clock[0]
    assert probe['probe']['expiresAt']==pytest.approx(start+120)
    clock[0]+=45
    apply_all(system,service,probe,native,True)
    assert service.get(CONTROL,value['id'])['healthyUntil']==pytest.approx(clock[0]+30)
    clock[0]+=31
    assert service.get(CONTROL,value['id'])['healthyUntil'] is None
    with pytest.raises(DomainError,match='stale'):apply_all(system,service,probe,native,True)
    clock[0]=start+120
    with pytest.raises(DomainError,match='expired'):service.authorize_job(jobs(system,probe,True)[0])



def test_probe_execution_window_cannot_outlive_transport_permission(system):
    clock=[time.time()];service,a=setup(system,clock);value=service.issue(CONTROL,a['id'],1,0,'short-config',ttl=60);native=Native(service)
    apply_all(system,service,value,native)
    probe=service.probe(CONTROL,value['id'],'short-probe')
    assert probe['probe']['expiresAt']==value['expiresAt']
    clock[0]+=45;apply_all(system,service,probe,native,True)
    assert service.get(CONTROL,value['id'])['healthyUntil']==value['expiresAt']


def test_read_only_inspect_retry_uses_native_idempotency_and_never_renews_old_sample(system,monkeypatch):
    clock=[time.time()];service,a=setup(system,clock);value=service.issue(CONTROL,a['id'],1,0,'fast-inspect-config');native=Native(service)
    apply_all(system,service,value,native)
    probe=service.probe(CONTROL,value['id'],'fast-inspect');job=jobs(system,probe,True)[0];start=clock[0];posted={};attempts=[]
    def factory(node):
        base=native.factory(node)
        class IdempotentNative:
            def request(self,method,path,body=None):
                if method=='POST':
                    assert set(json.loads(body['payload']))=={'operation','grant'}
                    assert json.loads(body['payload'])['operation']=='inspect'
                    key=(node,body['taskId']);attempts.append(key)
                    if key in posted:
                        assert posted[key]==body
                        return deepcopy(native.tasks[key])
                    posted[key]=deepcopy(body)
                assert not path.endswith('/capabilities')
                return base.request(method,path,body)
            def close(self):base.close()
        return IdempotentNative()
    monkeypatch.setattr(service.secrets,'reveal',lambda *a,**kw:pytest.fail('Inspection read private material'))
    native.unknown_post=True
    with pytest.raises(ReceiptWaitExpired):dispatch_transport(system.store,job,service=service,client_factory=factory)
    clock[0]+=10
    receipt=dispatch_transport(system.store,job,service=service,client_factory=factory)['receipt']
    assert receipt['checkedAt']==start and len(attempts)==2 and len(posted)==1
    dispatch_transport(system.store,jobs(system,probe,True)[1],service=service,client_factory=factory)
    assert service.get(CONTROL,value['id'])['healthyUntil']==pytest.approx(start+30)


@pytest.mark.parametrize('status',[None,'queued','running','retrying','pending','cancel_requested','succeeded','failed','cancelled','needs_attention'])
def test_batch_inventory_projects_only_its_own_job_statuses_and_original_issue_time(system,status):
    service,a=setup(system);issued=service.issue(CONTROL,a['id'],1,0,'status-projection')
    refs=issued['operations'];assert len(refs)==2
    first=refs[0]['operationId'];second=refs[1]['operationId']
    with system.store.engine.begin() as c:
        if status is None:c.execute(delete(repository.jobs).where(repository.jobs.c.id==first))
        else:c.execute(update(repository.jobs).where(repository.jobs.c.id==first).values(status=status))
        row=service.row(c,issued['id']);intent=service.intent(c,row)
    value=service.get(CONTROL,issued['id'])
    assert value['issuedAt']==intent['issuedAt'] and value['expiresAt']==intent['expiresAt']
    by_id={o['operationId']:o for o in value['operations']}
    assert by_id[first]['operationStatus']==status and by_id[second]['operationStatus']=='queued'
    assert all(set(o)=={'nodeId','operationId','operationStatus','failureConfirmed'} for o in value['operations'])
    assert all(o['failureConfirmed'] is False for o in value['operations'])
    assert 'payload' not in json.dumps(value) and 'PRIVATE KEY' not in json.dumps(value)


@pytest.mark.parametrize('status,code,kind,confirmed',[
    ('needs_attention','INTERNET_TRANSPORT_NATIVE_FAILED',KIND,True),
    ('failed','INTERNET_TRANSPORT_NATIVE_FAILED',KIND,True),
    ('needs_attention','RECEIPT_WAIT_EXPIRED',KIND,False),
    ('needs_attention','RuntimeError',KIND,False),
    ('needs_attention',None,KIND,False),
    ('queued','INTERNET_TRANSPORT_NATIVE_FAILED',KIND,False),
    ('cancelled','INTERNET_TRANSPORT_NATIVE_FAILED',KIND,False),
    ('succeeded','INTERNET_TRANSPORT_NATIVE_FAILED',KIND,False),
    ('needs_attention','INTERNET_TRANSPORT_NATIVE_FAILED','other-kind',False),
])
def test_failure_evidence_requires_reserved_native_verdict_not_attention_status(system,status,code,kind,confirmed):
    service,a=setup(system);issued=service.issue(CONTROL,a['id'],1,0,'failure-evidence')
    first=issued['operations'][0]['operationId']
    with system.store.engine.begin() as c:
        c.execute(update(repository.jobs).where(repository.jobs.c.id==first).values(status=status,error=code,kind=kind))
    value=service.get(CONTROL,issued['id'])
    public=next(o for o in value['operations'] if o['operationId']==first)
    assert public['failureConfirmed'] is confirmed
    assert 'error' not in public and 'input' not in public


@pytest.mark.parametrize('outcome',['failed','outcome-unknown','running','cancelled'])
def test_dispatch_marks_only_explicit_failed_native_task_for_early_repair(system,outcome):
    from platform_backend.infrastructure.data.agent import AgentTaskFailure
    from platform_backend.modules.network.transport_delivery import NATIVE_FAILURE_CODE
    service,a=setup(system);issued=service.issue(CONTROL,a['id'],1,0,'native-failure-proof')
    native=Native(service);base=native.factory
    def factory(node):
        inner=base(node)
        class Verdict:
            def request(self,method,path,body=None):
                value=inner.request(method,path,body)
                if isinstance(value,dict) and 'taskId' in value:
                    value={**value,'status':outcome,'result':{'privateKey':'never-reflect-native-error-input'}}
                return value
            def close(self):inner.close()
        return Verdict()
    error=AgentTaskFailure if outcome=='failed' else ReceiptWaitExpired if outcome in ('outcome-unknown','running') else DomainError
    with pytest.raises(error) as captured:
        dispatch_transport(system.store,jobs(system,issued)[0],service=service,client_factory=factory,timeout=0)
    assert 'never-reflect-native-error-input' not in str(captured.value)
    if outcome=='failed':assert captured.value.error_code==NATIVE_FAILURE_CODE
    else:assert not isinstance(captured.value,AgentTaskFailure)
    assert service.get(CONTROL,issued['id'])['confirmed'] is False
