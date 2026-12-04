"""Immutable relay outbox, native worker, scope checks and actual encrypted broker."""
from copy import deepcopy
import json,time
import pytest
from sqlalchemy import select,func,update,delete
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import ReceiptWaitExpired
from platform_backend.modules.network.relay_delivery import RelayDelivery,intents,probes,KIND
from platform_backend.modules.network.tests.test_egress_discovery import system,ADMIN
from platform_backend.modules.network.tests.test_transport_delivery import setup as data_setup,Native as DataNative,CONTROL,apply_all
from platform_backend.modules.network.egress_repository import Records
from platform_backend.modules.vps import repository
from platform_vps_worker.relay import dispatch_relay


def setup(system):
    data,a=data_setup(system);issued=data.issue(CONTROL,a['id'],1,0,'relay-data')
    apply_all(system,data,issued,DataNative(data))
    w,_=system.identity('ru1','svc-vpn')
    return RelayDelivery(system.service),a,w


def test_link_context_checks_current_pair_once_without_revealing_keys(system,monkeypatch):
    service,a,_=setup(system)
    original=service.transport.credentials.current;calls=[]
    def counted(*args,**kwargs):
        calls.append((args[1],args[2]));return original(*args,**kwargs)
    monkeypatch.setattr(service.transport.credentials,'current',counted)
    monkeypatch.setattr(service.secrets,'reveal',lambda *a,**k:pytest.fail('Context read a private key'))
    from platform_backend.modules.vps.control_routes import transaction
    with transaction(system.store,read_authority=True) as c:
        context=service.link_context(c,a['id'],a['incarnation'])
    assert set(context)=={a['gatewayVpsId'],a['exitVpsId']}
    assert calls==[(a['id'],a['incarnation'])]


@pytest.mark.parametrize('change',['incarnation','boolean-incarnation','revoked','secret-archive','secret-bind','secret-version','expired','superseded'])
def test_single_context_check_retains_all_current_authority_guards(system,monkeypatch,change):
    service,a,_=setup(system);incarnation=a['incarnation']
    from platform_backend.modules.network.transport_credentials import link_credentials
    from platform_backend.modules.secrets.repository import SecretRecords
    if change=='incarnation':incarnation+=1
    elif change=='boolean-incarnation':incarnation=True
    elif change=='revoked':repository.update_agent(system.store,'de',desired_status='revoked')
    elif change.startswith('secret-'):
        with system.store.engine.begin() as c:
            row=c.execute(select(link_credentials).where(link_credentials.c.link_id==a['id'])).mappings().one()
            records=SecretRecords(c);secret=records.one(row['client_id'])
            if change=='secret-archive':secret=secret.model_copy(update={'status':'archived'})
            elif change=='secret-version':secret=secret.model_copy(update={'currentVersion':secret.currentVersion+1})
            else:
                from platform_backend.modules.secrets.models import Availability
                secret=secret.model_copy(update={'bindings':[Availability(projectId='project')]})
            records.save(secret)
    elif change=='expired':
        service.transport.credentials.clock=lambda:time.time()+7200
    else:service.transport.issue(CONTROL,a['id'],a['incarnation'],1,'new-unconfirmed-pair')
    monkeypatch.setattr(service.secrets,'reveal',lambda *a,**k:pytest.fail('Invalid context read a private key'))
    from platform_backend.modules.vps.control_routes import transaction
    with transaction(system.store,read_authority=True) as c,pytest.raises(DomainError):
        service.link_context(c,a['id'],incarnation)


class Missing(Exception):status_code=404
class Native:
    def __init__(self,service,*,unknown=False,after=None):self.service=service;self.unknown=unknown;self.after=after;self.tasks={};self.posts=[];self.closed=[]
    def factory(self,node):
        parent=self
        class Client:
            def request(self,method,path,body=None):
                if path.endswith('/capabilities'):
                    if parent.after:parent.after('capability')
                    return {'version':1,'features':['internet-relay-v1']}
                if method=='POST' and (node,body['taskId']) in parent.tasks:
                    prior=next(v for v in parent.posts if v['taskId']==body['taskId'])
                    assert prior==body # Same durable task never executes twice.
                    parent.posts.append(deepcopy(body))
                    if parent.after:parent.after('receipt')
                    return deepcopy(parent.tasks[node,body['taskId']])
                if method=='POST':
                    parent.posts.append(deepcopy(body));command=json.loads(body['payload']);operation=command['operation']
                    receipt={**command['grant'],'status':{'configure':'configured','withdraw':'denied','inspect':'http-ready'}[operation]}
                    if operation=='inspect':receipt.update(protocol='http-relay-admission-v1',checkedAt=parent.service.clock())
                    value={'taskId':body['taskId'],'status':'succeeded','result':receipt};parent.tasks[node,body['taskId']]=value
                    if parent.unknown:
                        import httpx
                        parent.unknown=False;raise httpx.ReadTimeout('lost response')
                else:
                    value=parent.tasks.get((node,path.rsplit('/',1)[-1]))
                    if value is None:raise Missing()
                if parent.after:parent.after('receipt')
                return deepcopy(value)
            def close(self):parent.closed.append(node)
        return Client()


def run(system,service,value,native,*,probe=False):
    job=system.store.get_job(value['probe']['operationId'] if probe else value['operationId'])
    return dispatch_relay(system.store,job,service=service,client_factory=native.factory,pause=lambda _:None)


def test_immutable_public_intent_private_only_on_submit_configure_and_probe_are_distinct(system):
    service,a,w=setup(system);value=service.issue(w,'ru1','proxy',None,0,'first')
    assert not value['confirmed'] and value['healthyUntil'] is None
    assert service.issue(w,'ru1','proxy',None,0,'first')==value
    native=Native(service);run(system,service,value,native)
    configured=service.get(w,value['id']);assert configured['confirmed'] and configured['healthyUntil'] is None
    probe=service.probe(w,value['id'],'readiness');run(system,service,probe,native,probe=True)
    assert service.get(w,value['id'])['healthyUntil']>time.time()
    command=json.loads(native.posts[0]['payload']);private=command['configuration']['spec']['tls']['privateKey']
    assert 'PRIVATE KEY' in private and 'PRIVATE' not in repr(service.authorize_job(system.store.get_job(value['operationId'])))
    with system.store.engine.connect() as c:
        rows=[dict(r) for r in c.execute(select(intents)).mappings()]
        assert private not in json.dumps(rows) and 'privateKey' not in json.dumps(rows)
        jobs=c.execute(select(repository.jobs.c.input).where(repository.jobs.c.kind==KIND)).scalars().all()
        assert all(set(json.loads(raw))=={'deliveryId','probeId'} for raw in jobs)
    assert command['grant']['sequence']==1 and native.posts[0]['fence']==2**32+1
    assert json.loads(native.posts[1]['payload'])=={'operation':'inspect','grant':command['grant']}


def test_lost_post_reads_same_task_without_decrypting_or_replaying(system,monkeypatch):
    service,a,w=setup(system);value=service.issue(w,'ru1','proxy',None,0,'first');native=Native(service,unknown=True)
    with pytest.raises(ReceiptWaitExpired):run(system,service,value,native)
    assert len(native.posts)==1
    monkeypatch.setattr(service.secrets,'reveal',lambda *a,**k:pytest.fail('Cached receipt caused private read'))
    run(system,service,value,native);assert service.get(w,value['id'])['confirmed'] and len(native.posts)==1


@pytest.mark.parametrize('change',['controller','source','target','pin','identity','signing','tls','config','peer'])
def test_current_authority_changes_deny_before_private_read(system,monkeypatch,change):
    service,a,w=setup(system);value=service.issue(w,'ru1','proxy',None,0,'first')
    if change=='controller':system.workloads.repository.revoke(w['id'])
    elif change=='source':system.store.save_host('source',status='detached')
    elif change=='target':repository.update_agent(system.store,'ru1',desired_status='revoked')
    elif change=='identity':repository.update_agent(system.store,'ru1',remote_identity='agent_'+'f'*32)
    elif change in ('pin','peer'):
        node='de' if change=='peer' else 'ru1';host=system.store.host(node);public=json.loads(host['public']);public['hostKeyFingerprint']='SHA256:changed'
        system.store.save_host(node,public=json.dumps(public))
    elif change in ('signing','tls'):
        with system.store.engine.connect() as c:plan=json.loads(c.scalar(select(intents.c.plan).where(intents.c.id==value['id'])))
        ref=system.config['proxies'][0]['signingSecretRef'] if change=='signing' else plan['tls']['credentialRef']
        secret=service.secrets.get(ADMIN,ref);service.secrets.archive(ADMIN,ref,secret.revision)
    else:
        config=deepcopy(system.config);config['bindings'][0]['leaseSeconds']=60
        system.service.configure(ADMIN,config,1,'changed')
    monkeypatch.setattr(service.secrets,'reveal',lambda *a,**k:pytest.fail('Stale authority private read'))
    with pytest.raises(DomainError):run(system,service,value,Native(service))


def test_higher_sequence_and_withdrawal_fence_pending_and_confirmed_positive(system):
    service,a,w=setup(system);first=service.issue(w,'ru1','proxy',None,0,'one');native=Native(service)
    run(system,service,first,native)
    pending=service.issue(w,'ru1','proxy',None,1,'two')
    with pytest.raises(DomainError):run(system,service,first,native)
    denied=service.withdraw(w,first['componentId'],2,'cancel')
    with pytest.raises(DomainError):run(system,service,pending,native)
    run(system,service,denied,native)
    assert service.get(w,denied['id'])['confirmed'] and service.get(w,first['id'])['healthyUntil'] is None
    assert json.loads(native.posts[-1]['payload'])['operation']=='withdraw'


def test_probe_supersession_wrong_receipt_and_revocation_during_ack_fail_closed(system):
    service,a,w=setup(system);value=service.issue(w,'ru1','proxy',None,0,'first');native=Native(service);run(system,service,value,native)
    one=service.probe(w,value['id'],'one');two=service.probe(w,value['id'],'two')
    run(system,service,one,native,probe=True)
    run(system,service,two,native,probe=True)
    with pytest.raises(DomainError):run(system,service,one,native,probe=True)
    three=service.probe(w,value['id'],'three')
    def revoke(where):
        if where=='receipt':system.workloads.repository.revoke(w['id'])
    with pytest.raises(DomainError):run(system,service,three,Native(service,after=revoke),probe=True)
    with system.store.engine.connect() as c:assert c.scalar(select(probes.c.ack).where(probes.c.id==three['probe']['id']))=='{}'


def test_component_cas_atomic_idempotency_and_wrong_workload(system,monkeypatch):
    service,a,w=setup(system)
    with pytest.raises(DomainError):service.issue(system.workload,'ru1','proxy',None,0,'not-controller')
    original=service.store.enqueue
    monkeypatch.setattr(service.store,'enqueue',lambda *a,**k:(_ for _ in ()).throw(RuntimeError('controlled enqueue fault')))
    with pytest.raises(RuntimeError):service.issue(w,'ru1','proxy',None,0,'fault')
    with system.store.engine.connect() as c:assert c.scalar(select(func.count()).select_from(intents))==0
    monkeypatch.setattr(service.store,'enqueue',original)
    first=service.issue(w,'ru1','proxy',None,0,'one')
    with pytest.raises(DomainError):service.issue(w,'ru1','proxy',None,0,'one',ttl=60)
    with pytest.raises(DomainError):service.issue(w,'ru1','proxy',None,0,'different')
    sibling,_=system.identity('ru1','svc-vpn')
    with pytest.raises(DomainError):service.get(sibling,first['id'])


def test_schema37_upgrade_keeps_existing_network_jobs_and_credentials(system):
    from platform_backend.modules.vps.schema import initialize,versions
    with system.store.engine.begin() as c:
        before=Records(c).config();jobs=[tuple(r) for r in c.execute(select(repository.jobs))]
        probes.drop(c);intents.drop(c);c.execute(delete(versions).where(versions.c.version==38))
    initialize(system.store.engine);initialize(system.store.engine)
    with system.store.engine.connect() as c:
        assert Records(c).config()==before and jobs==[tuple(r) for r in c.execute(select(repository.jobs))]
        assert c.scalar(select(func.max(versions.c.version)))==38


@pytest.mark.parametrize('bad',[{'layoutDigest':'f'*64},{'generation':True},{'privateKey':'not-public'}])
def test_invalid_native_receipt_never_enters_ack(system,bad):
    service,a,w=setup(system);value=service.issue(w,'ru1','proxy',None,0,'first');native=Native(service)
    def factory(node):
        client=native.factory(node)
        class Altered:
            def request(self,*args,**kwargs):
                result=client.request(*args,**kwargs)
                if result.get('status')=='succeeded':result['result'].update(bad)
                return result
            def close(self):client.close()
        return Altered()
    with pytest.raises(DomainError):dispatch_relay(system.store,system.store.get_job(value['operationId']),service=service,client_factory=factory)
    with system.store.engine.connect() as c:assert c.scalar(select(intents.c.ack).where(intents.c.id==value['id']))=='{}'


def test_controller_http_api_auth_scope_no_store_and_no_private_request_fields(system):
    from fastapi.testclient import TestClient
    from platform_backend.app import create_app
    service,a,w=setup(system)
    # Retrieve this precise identity's authorization without accepting a caller
    # supplied workload/host in request bodies.
    w,authorization=system.identity('ru1','svc-vpn')
    app=create_app(system.store,'operator-token-must-not-own-relay-api')
    app.state.internet_egress.catalog=system.service.catalog
    path='/api/v1/network/internet/controller/relays'
    with TestClient(app) as client:
        assert client.get(path).status_code==401
        assert client.get(path,headers={'Authorization':'Bearer operator-token-must-not-own-relay-api'}).status_code==401
        headers={'Authorization':authorization,'Idempotency-Key':'http-one'}
        assert client.get(path,headers={'Authorization':system.authorization}).status_code==403
        observed=client.get(path,headers=headers);assert observed.status_code==200 and observed.headers['Cache-Control']=='no-store'
        body=dict(nodeId='ru1',role='proxy',expectedSequence=0,revision=1,generation=1)
        assert client.post(path+'/deliveries',json={**body,'privateKey':'forbidden'},headers=headers).status_code==422
        assert client.post(path+'/deliveries',json={**body,'revision':2},headers=headers).status_code==412
        issued=client.post(path+'/deliveries',json=body,headers=headers);assert issued.status_code==202,issued.text
        ident=issued.json()['id'];assert issued.headers['Cache-Control']=='no-store'
        assert 'PRIVATE KEY' not in issued.text and 'privateKey' not in issued.text
        assert client.get(path+'/deliveries/'+ident,headers=headers).status_code==200
        _,other=system.identity('ru1','svc-vpn')
        assert client.get(path+'/deliveries/'+ident,headers={'Authorization':other}).status_code==403
        cancel=client.post(path+'/components/'+issued.json()['componentId']+'/withdrawals',json={'expectedSequence':1,'revision':1,'generation':1},
            headers={**headers,'Idempotency-Key':'http-cancel'})
        assert cancel.status_code==202 and cancel.json()['operation']=='withdraw'


def test_an_unrelated_proxy_archived_signer_does_not_block_this_component_planning(system):
    service,a,w=setup(system)
    other=system.service.create_proxy_key(ADMIN,'ru2');config=deepcopy(system.config)
    config['proxies'][1]['signingSecretRef']=other['signingSecretRef']
    system.service.configure(ADMIN,config,1,'independent-proxy-key')
    secret=service.secrets.get(ADMIN,other['signingSecretRef']);service.secrets.archive(ADMIN,secret.id,secret.revision)
    value=service.issue(w,'ru1','proxy',None,0,'unrelated-key-failure')
    run(system,service,value,Native(service));assert service.get(w,value['id'])['confirmed']


@pytest.mark.skipif(not __import__('os').environ.get('PLATFORM_TEST_POSTGRES_URL'),reason='Set PLATFORM_TEST_POSTGRES_URL')
def test_postgres_component_cas_and_final_ack_locks_consumer_revoke(tmp_path,monkeypatch):
    import importlib,os,threading
    from uuid import uuid4
    from concurrent.futures import ThreadPoolExecutor,TimeoutError
    from sqlalchemy import create_engine
    from platform_backend.modules.vps.repository import Store
    module=importlib.import_module('platform_backend.modules.network.tests.test_egress_discovery')
    admin=create_engine(os.environ['PLATFORM_TEST_POSTGRES_URL']);schema='relay_outbox_'+uuid4().hex
    with admin.begin() as c:c.exec_driver_sql('CREATE SCHEMA '+schema)
    url=admin.url.update_query_dict({'options':'-csearch_path='+schema})
    monkeypatch.setattr(module,'Store',lambda _url,key,state_dir:Store(url,key,state_dir))
    fixture=module.system.__wrapped__(tmp_path);release=threading.Event()
    try:
        system=next(fixture);service,a,w=setup(system)
        def issue(key):
            try:return service.issue(w,'ru1','proxy',None,0,key)
            except DomainError:return None
        with ThreadPoolExecutor(max_workers=2) as pool:values=list(pool.map(issue,['one','two']))
        successful=[v for v in values if v];assert len(successful)==1
        value=successful[0];job=system.store.get_job(value['operationId']);grant=service.authorize_job(job).authority
        receipt={**grant,'status':'configured'};locked=threading.Event();revoking=threading.Event()
        original=system.service._catalog_scope
        def scope_checked(scope, connection=None):
            result=original(scope, connection)
            if threading.current_thread().name.startswith('relay-final') and scope.serviceId=='svc-ai':
                locked.set();assert release.wait(5)
            return result
        monkeypatch.setattr(system.service,'_catalog_scope',scope_checked)
        def revoke():revoking.set();system.workloads.repository.revoke(system.workload['id'])
        with ThreadPoolExecutor(max_workers=1,thread_name_prefix='relay-final') as ack_pool,ThreadPoolExecutor(max_workers=1) as other:
            ack=ack_pool.submit(service.acknowledge,job,receipt)
            assert locked.wait(5)
            revoked=other.submit(revoke);assert revoking.wait(5)
            try:
                with pytest.raises(TimeoutError):revoked.result(.2)
            finally:release.set()
            assert ack.result(5)['receipt']==receipt;revoked.result(5)
        with pytest.raises(DomainError):service.authorize_job(job,read_keys=True)
    finally:
        release.set();fixture.close()
        with admin.begin() as c:c.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()


def test_controller_metadata_http_needs_no_signing_key_reveal(system,monkeypatch):
    from fastapi.testclient import TestClient
    from platform_backend.app import create_app
    service,a,w=setup(system);w,authorization=system.identity('ru1','svc-vpn')
    app=create_app(system.store,'operator-not-controller');app.state.internet_egress.catalog=system.service.catalog
    monkeypatch.setattr(app.state.internet_egress,'proxy_signing_key',lambda *a,**k:pytest.fail('Metadata read a signing key'))
    with TestClient(app) as client:
        response=client.get('/api/v1/network/internet/controller/configuration',headers={'Authorization':authorization})
        assert response.status_code==200,response.text
        assert response.json()['verificationKeys']=={} and response.json()['configuration']['topology']
        assert response.headers['Cache-Control']=='no-store' and 'PRIVATE KEY' not in response.text



def test_queued_relay_probe_gets_thirty_seconds_of_actual_evidence(system):
    service,a,w=setup(system);clock=[time.time()];service.clock=lambda:clock[0]
    value=service.issue(w,'ru1','proxy',None,0,'delayed-config');native=Native(service);run(system,service,value,native)
    probe=service.probe(w,value['id'],'delayed-probe');start=clock[0]
    assert probe['probe']['expiresAt']==pytest.approx(start+120)
    clock[0]+=45;run(system,service,probe,native,probe=True)
    assert service.get(w,value['id'])['healthyUntil']==pytest.approx(clock[0]+30)
    clock[0]+=31
    assert service.get(w,value['id'])['healthyUntil'] is None
    with pytest.raises(DomainError,match='stale'):run(system,service,probe,native,probe=True)
    clock[0]=start+120
    with pytest.raises(DomainError,match='expired'):run(system,service,probe,native,probe=True)



def test_relay_probe_execution_window_is_clipped_by_its_grant(system):
    service,a,w=setup(system);clock=[time.time()];service.clock=lambda:clock[0]
    value=service.issue(w,'ru1','proxy',None,0,'short-config',ttl=60);native=Native(service);run(system,service,value,native)
    probe=service.probe(w,value['id'],'short-probe')
    assert probe['probe']['expiresAt']==value['expiresAt']
    clock[0]+=45;run(system,service,probe,native,probe=True)
    assert service.get(w,value['id'])['healthyUntil']==value['expiresAt']


def test_inventory_keeps_retired_targets_without_loading_delivery_history(system):
    from sqlalchemy import insert,event
    service,a,w=setup(system)
    issued=service.issue(w,'ru1','proxy',None,0,'inventory-current')
    with system.store.engine.begin() as c:
        template=dict(c.execute(select(intents).where(intents.c.id==issued['id'])).mappings().one())
        for component in (issued['componentId'],'retired-proxy','retired-exit'):
            for sequence in range(1,25):
                row={**template,'id':component+'-'+str(sequence),'component_id':component,
                    'node_id':'old-node' if component.startswith('retired') else 'ru1',
                    'generation':0,'sequence':sequence,'idempotency':'history-'+component+'-'+str(sequence),
                    'view':'x'*65536,'contexts':'x'*65536,'ack':'x'*65536}
                plan=json.loads(template['plan'])
                if component=='retired-exit':
                    plan['grant']['role']='exit';plan['configuration']['dataLinkId']='old-link'
                row['plan']=json.dumps(plan)
                c.execute(insert(intents).values(**row))
    statements=[]
    def observe(c,cursor,statement,parameters,context,executemany):
        statements.append(statement)
    event.listen(system.store.engine,'before_cursor_execute',observe)
    try:
        with system.store.engine.connect() as c:
            rows=list(service.retired_components(c,(issued['componentId'],)))
    finally:event.remove(system.store.engine,'before_cursor_execute',observe)
    assert len(rows)==2 and {row['component_id'] for row in rows}=={'retired-proxy','retired-exit'}
    assert all(set(row)=={'component_id','node_id','plan'} for row in rows)
    # A growing history must not fetch large snapshots, context or ACK payloads
    # just to identify a component that still needs a withdrawal.
    assert len(statements)==1
    assert all('internet_relay_deliveries.'+column not in statements[0]
               for column in ('view','contexts','ack','controller'))
    inventory=service.inventory(w)
    retired={row['componentId']:row for row in inventory['components'] if not row['desired']}
    assert set(retired)=={'retired-proxy','retired-exit'}
    assert retired['retired-proxy']['role']=='proxy' and retired['retired-proxy']['dataLinkId'] is None
    assert retired['retired-exit']['role']=='exit' and retired['retired-exit']['dataLinkId']=='old-link'
    assert all(row['delivery'] is None and not row['availableDataLinkIds'] for row in retired.values())
    assert next(row for row in inventory['components'] if row['componentId']==issued['componentId'])['desired']


def test_retired_identity_selection_preserves_oldest_generation_then_sequence(system):
    from sqlalchemy import insert
    service,a,w=setup(system)
    issued=service.issue(w,'ru1','proxy',None,0,'identity-selection')
    with system.store.engine.begin() as c:
        template=dict(c.execute(select(intents).where(intents.c.id==issued['id'])).mappings().one())
        # Insert out of order. Later generations must not change the original
        # withdrawal target, and no known component needs a historical plan.
        for generation,sequence in ((3,1),(1,3),(1,2)):
            ident=f'historical-{generation}-{sequence}'
            c.execute(insert(intents).values(**{**template,'id':ident,'component_id':'retired',
                'node_id':ident,'generation':generation,'sequence':sequence,'idempotency':ident}))
        rows=list(service.retired_components(c,(issued['componentId'],)))
        assert len(rows)==1 and rows[0]['node_id']=='historical-1-2'
        assert len(list(service.retired_components(c,())))==2
        assert not list(service.retired_components(c,(issued['componentId'],'retired')))


@pytest.mark.skipif(not __import__('os').environ.get('PLATFORM_TEST_POSTGRES_URL'),reason='Set PLATFORM_TEST_POSTGRES_URL')
@pytest.mark.parametrize('check',[test_inventory_keeps_retired_targets_without_loading_delivery_history,
                                 test_retired_identity_selection_preserves_oldest_generation_then_sequence])
def test_postgres_retired_inventory(tmp_path,monkeypatch,check):
    import importlib,os
    from uuid import uuid4
    from sqlalchemy import create_engine
    from platform_backend.modules.vps.repository import Store
    module=importlib.import_module('platform_backend.modules.network.tests.test_egress_discovery')
    admin=create_engine(os.environ['PLATFORM_TEST_POSTGRES_URL']);schema='relay_inventory_'+uuid4().hex
    with admin.begin() as c:c.exec_driver_sql('CREATE SCHEMA '+schema)
    url=admin.url.update_query_dict({'options':'-csearch_path='+schema})
    monkeypatch.setattr(module,'Store',lambda _url,key,state_dir:Store(url,key,state_dir))
    fixture=module.system.__wrapped__(tmp_path)
    try:check(next(fixture))
    finally:
        fixture.close()
        with admin.begin() as c:c.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()


def test_read_only_relay_inspection_retries_identical_task_without_private_read(system,monkeypatch):
    service,a,w=setup(system);clock=[time.time()];service.clock=lambda:clock[0]
    value=service.issue(w,'ru1','proxy',None,0,'fast-config');native=Native(service);run(system,service,value,native)
    probe=service.probe(w,value['id'],'fast-probe');start=clock[0];posted={};attempts=[]
    def factory(node):
        base=native.factory(node)
        class IdempotentNative:
            def request(self,method,path,body=None):
                if method=='POST':
                    assert json.loads(body['payload'])['operation']=='inspect'
                    assert set(json.loads(body['payload']))=={'operation','grant'}
                    key=(node,body['taskId']);attempts.append(key)
                    if key in posted:
                        assert posted[key]==body
                        return deepcopy(native.tasks[key])
                    posted[key]=deepcopy(body)
                assert not path.endswith('/capabilities')
                return base.request(method,path,body)
            def close(self):base.close()
        return IdempotentNative()
    job=system.store.get_job(probe['probe']['operationId']);monkeypatch.setattr(service.secrets,'reveal',lambda *a,**kw:pytest.fail('Inspection read private material'))
    native.unknown=True
    with pytest.raises(ReceiptWaitExpired):dispatch_relay(system.store,job,service=service,client_factory=factory)
    clock[0]+=10
    receipt=dispatch_relay(system.store,job,service=service,client_factory=factory)['receipt']
    assert receipt['checkedAt']==start and len(attempts)==2 and len(posted)==1
    assert service.get(w,value['id'])['healthyUntil']==pytest.approx(start+30)


def test_managed_proxy_plan_listener_and_tls_match_assigned_private_endpoint(system):
    service,a,w=setup(system)
    changed=deepcopy(system.config);address=system.store.host('ru1')['mesh_ip'];changed['proxies'][0]['url']='https://'+address+':8443'
    system.service.configure(ADMIN,changed,1,'private-proxy-endpoint')
    from platform_backend.modules.network.transport_delivery import TransportDelivery
    data=TransportDelivery(system.store,system.service.secrets)
    renewed=data.issue(CONTROL,a['id'],1,1,'private-proxy-data');apply_all(system,data,renewed,DataNative(data))
    value=service.issue(w,'ru1','proxy',None,0,'private-proxy-plan');native=Native(service)
    run(system,service,value,native)
    command=json.loads(native.posts[0]['payload']);spec=command['configuration']['spec']
    assert spec['listen']==[address] and spec['port']==8443
    assert spec['tls']['serverName']==address
    target=next(n for n in system.service.controller_configuration(w)['nodes'] if n['vpsId']=='ru1')
    assert spec['listen']!=[target['transportHost']]


def test_application_configuration_with_existing_relay_uses_one_connection(system):
    """Existing relay plans revalidate bindings without borrowing another connection."""
    from sqlalchemy import create_engine

    broker, allocation, workload = setup(system)
    broker.issue(workload, 'ru1', 'proxy', None, 0, 'single-connection-relay')
    engine = system.store.engine
    limited = create_engine(engine.url, pool_size=1, max_overflow=0, pool_timeout=0.1)
    engine.dispose()
    engine.pool = limited.pool
    try:
        response = system.service.application_configuration(workload)
        assert response['revision'] == 1
        assert engine.pool.checkedout() == 0
    finally:
        limited.dispose()
