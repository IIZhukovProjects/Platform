"""Central WG policy high-water, current authority and reference-only delivery."""
from copy import deepcopy
import json,time
import pytest
from sqlalchemy import select,delete,update,func
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import ReceiptWaitExpired
from platform_backend.modules.network.wg_forward_delivery import WGForwardDelivery,policies,intents,PATH,KIND
from platform_backend.modules.network.wg_forward_policy import authority
from platform_backend.modules.network.tests.test_egress_discovery import system,ADMIN
from platform_backend.modules.network.tests.test_node_operations import request as peer_request
from platform_backend.modules.network.tests.test_transport_credentials import broker
from platform_backend.modules.network.tests.test_transport_delivery import CONTROL,Native as DataNative,apply_all
from platform_backend.modules.network.transport_delivery import TransportDelivery
from platform_backend.modules.vps import repository
from platform_vps_worker.wg_forward import dispatch_forward


def setup(system):
    body=peer_request(system);_,a=broker(system)
    data=TransportDelivery(system.store,system.service.secrets,controller_service=system.service)
    value=data.issue(CONTROL,a['ru1','de']['id'],1,0,'wg-data');apply_all(system,data,value,DataNative(data))
    w,token=system.identity('ru1','svc-vpn');service=WGForwardDelivery(system.service)
    policy=service.publish(w,body.catalog,{'ru1':body.selections},0,'policy',2,1)
    return service,w,token,body,policy,a


class Missing(Exception):status_code=404
class Native:
    def __init__(self,*,unknown=False,after=None,complete=False):self.tasks={};self.posts=[];self.submissions=[];self.payloads={};self.unknown=unknown;self.after=after;self.complete=complete
    def factory(self,node):
        parent=self
        class Client:
            def request(self,method,path,body=None):
                if path.endswith('/capabilities'):return {'version':1,'features':['internet-wg-forward-v1']}
                if method=='POST':
                    parent.submissions.append(deepcopy(body))
                    key=(node,body['taskId'])
                    if key in parent.tasks:
                        assert parent.payloads[key]==body,'Native task IDs bind an exact immutable payload'
                        return deepcopy(parent.tasks[key])
                    parent.payloads[key]=deepcopy(body)
                    parent.posts.append(deepcopy(body));command=json.loads(body['payload'])
                    value=dict(taskId=body['taskId'],status='succeeded',result={**authority(command['grant']),
                        'status':'configured' if command['operation']=='configure' else 'denied',
                        'installedTuples':2*len(command['grant']['paths']) if parent.complete and command['operation']=='configure' else 0})
                    parent.tasks[node,body['taskId']]=value
                    if parent.unknown:
                        import httpx
                        parent.unknown=False;raise httpx.ReadTimeout('Lost response')
                else:
                    value=parent.tasks.get((node,path.rsplit('/',1)[-1]))
                    if value is None:raise Missing()
                if parent.after:parent.after()
                return deepcopy(value)
            def close(self):pass
        return Client()


def run(system,service,value,native):return dispatch_forward(system.store,system.store.get_job(value['operationId']),service=service,client_factory=native.factory,pause=lambda _:None)
def issue(service,w,policy,node='ru1',expected=0,key='one'):
    return service.issue(w,node,policy['id'],expected,key,2,1)


def test_policy_and_selector_only_outbox_bind_current_scope_and_do_not_reveal_any_key(system,monkeypatch):
    service,w,token,body,policy,a=setup(system)
    monkeypatch.setattr(service.service.secrets,'reveal',lambda *a,**k:pytest.fail('Forwarding read a private key'))
    value=issue(service,w,policy);assert not value['confirmed'] and value['current']
    assert issue(service,w,policy)==value
    native=Native();run(system,service,value,native)
    observed=service.get(w,value['id']);assert observed['confirmed'] and observed['current']
    command=json.loads(native.posts[0]['payload']);assert command['configuration']['selections']=={'ru1':body.selections}
    assert len(command['grant']['paths'])==1 and 'PRIVATE' not in json.dumps(command)
    assert native.posts[0]['fence']==2*2**32+1
    with system.store.engine.connect() as c:
        assert json.loads(system.store.get_job(value['operationId'])['input'])=={'deliveryId':value['id']}
    assert 'healthyUntil' not in observed # Configure is not readiness proof.


def test_lost_response_resubmits_same_id_without_native_execution_replay(system):
    service,w,_,body,policy,a=setup(system);value=issue(service,w,policy);native=Native(unknown=True)
    with pytest.raises(ReceiptWaitExpired):run(system,service,value,native)
    run(system,service,value,native);assert len(native.posts)==1 and len(native.submissions)==2 and native.submissions[0]==native.submissions[1] and service.get(w,value['id'])['confirmed']


@pytest.mark.parametrize('change',['controller','target','pin','peer','config','new-policy','new-intent'])
def test_current_guards_reject_before_http_or_after_root_result(system,change):
    service,w,_,body,policy,a=setup(system);value=issue(service,w,policy)
    if change=='controller':system.workloads.repository.revoke(w['id'])
    elif change=='target':repository.update_agent(system.store,'ru1',desired_status='revoked')
    elif change in ('pin','peer'):
        node='ru1' if change=='pin' else 'de';host=system.store.host(node);public=json.loads(host['public']);public['hostKeyFingerprint']='SHA256:changed'
        system.store.save_host(node,public=json.dumps(public))
    elif change=='config':system.service.configure(ADMIN,system.node_config,2,'new-config')
    elif change=='new-policy':service.publish(w,body.catalog,{'ru1':{}},1,'new-policy',2,1)
    else:issue(service,w,policy,expected=1,key='new-intent')
    native=Native()
    with pytest.raises(DomainError):run(system,service,value,native)
    assert not native.posts


def test_high_water_catalog_node_jobs_and_controller_handover_are_fenced(system):
    service,w,_,body,policy,a=setup(system)
    old_peer=system.service.submit_node(w,body,'peer')
    newer=body.catalog.model_dump(mode='json');newer['revision']=2;newer['devices'][0].update(enabled=False,revision=2)
    import hashlib
    newer['policyHash']='sha256:'+hashlib.sha256(json.dumps({k:v for k,v in newer.items() if k!='policyHash'},sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()).hexdigest()
    service.publish(w,newer,{'ru1':{}},1,'revoke',2,1)
    with pytest.raises(DomainError):system.service.authorize_node_job(system.store.get_job(old_peer['operationId']))
    with pytest.raises(DomainError):service.publish(w,body.catalog,{'ru1':body.selections},2,'rollback',2,1)
    successor,_=system.identity('ru1','svc-vpn')
    view=service.inventory(successor);assert view['policy'] is None and view['policySequence']==2
    latest=service.publish(successor,newer,{'ru1':{}},2,'successor',2,1)
    with pytest.raises(DomainError):issue(service,w,latest)
    assert latest['sequence']==3


def test_newly_available_selected_link_reprojects_without_expanding_device_pool(system):
    service,w,_,body,policy,a=setup(system)
    # RU1 NL is not selected and not configured: it never blocks DE.
    first=issue(service,w,policy);assert first['current']
    from platform_backend.modules.network.transport_credentials import deliveries as transport_intents
    data=TransportDelivery(system.store,system.service.secrets,controller_service=system.service)
    deny=data.issue(CONTROL,a['ru1','de']['id'],1,1,'deny',operation='withdraw')
    assert not service.get(w,first['id'])['current']
    empty=issue(service,w,policy,expected=1,key='empty')
    with system.store.engine.connect() as c:command=json.loads(service.row(c,empty['id'])['command'])
    assert command['grant']['paths']==[] and command['configuration']['selections']=={'ru1':{}}


def test_withdrawal_fences_pending_positive_and_final_ack_rechecks_policy(system):
    service,w,_,body,policy,a=setup(system);value=issue(service,w,policy)
    denied=service.withdraw(w,'ru1',1,'deny',2,1)
    with pytest.raises(DomainError):run(system,service,value,Native())
    run(system,service,denied,Native());assert service.get(w,denied['id'])['confirmed']
    fresh=issue(service,w,policy,expected=2,key='recover')
    def revoke():service.publish(w,body.catalog,{'ru1':{}},1,'changed',2,1)
    with pytest.raises(DomainError):run(system,service,fresh,Native(after=revoke))
    with system.store.engine.connect() as c:assert c.scalar(select(intents.c.ack).where(intents.c.id==fresh['id']))=='{}'


def test_policy_and_intent_cas_rollback_on_enqueue_and_bad_receipt(system,monkeypatch):
    service,w,_,body,policy,a=setup(system)
    with pytest.raises(DomainError):service.publish(w,body.catalog,{'ru1':{}},0,'race',2,1)
    original=service.store.enqueue
    monkeypatch.setattr(service.store,'enqueue',lambda *a,**k:(_ for _ in ()).throw(RuntimeError('enqueue fault')))
    with pytest.raises(RuntimeError):issue(service,w,policy)
    with system.store.engine.connect() as c:assert c.scalar(select(func.count()).select_from(intents))==0
    monkeypatch.setattr(service.store,'enqueue',original);value=issue(service,w,policy)
    job=system.store.get_job(value['operationId']);good={**service.authorize_job(job).authority,'status':'configured','installedTuples':0}
    for bad in ({'sequence':True},{'grantDigest':'f'*64},{'installedTuples':True},{'privateKey':'never-public'}):
        with pytest.raises(DomainError):service.acknowledge(job,{**good,**bad})


def test_real_workload_api_denies_operator_and_raw_grant_fields(system):
    from fastapi.testclient import TestClient
    from platform_backend.app import create_app
    service,w,token,body,policy,a=setup(system);app=create_app(system.store,'operator-not-workload');app.state.internet_egress.catalog=system.service.catalog
    headers={'Authorization':token,'Idempotency-Key':'api'}
    with TestClient(app) as client:
        assert client.get(PATH).status_code==401
        assert client.get(PATH,headers={'Authorization':'Bearer operator-not-workload'}).status_code==401
        assert client.get(PATH,headers={'Authorization':system.authorization}).status_code==403
        result=client.get(PATH,headers=headers);assert result.status_code==200 and result.headers['Cache-Control']=='no-store'
        request=dict(nodeId='ru1',policyId=policy['id'],expectedSequence=0,revision=2,generation=1)
        assert client.post(PATH+'/deliveries',headers=headers,json={**request,'grant':{}}).status_code==422
        assert client.post(PATH+'/deliveries',headers=headers,json={**request,'revision':1}).status_code==412
        value=client.post(PATH+'/deliveries',headers=headers,json=request);assert value.status_code==202,value.text
        assert client.get(PATH+'/deliveries/'+value.json()['id'],headers=headers).status_code==200
        assert 'PRIVATE' not in value.text


def test_schema38_upgrade_preserves_existing_config_jobs_and_transports(system):
    from platform_backend.modules.vps.schema import initialize,versions
    from platform_backend.modules.network.egress_repository import Records
    with system.store.engine.begin() as c:
        before=Records(c).config();jobs=[tuple(r) for r in c.execute(select(repository.jobs))]
        before_versions=list(c.scalars(select(versions.c.version).order_by(versions.c.version)))
        intents.drop(c);policies.drop(c);c.execute(delete(versions).where(versions.c.version==38))
    initialize(system.store.engine);initialize(system.store.engine)
    with system.store.engine.connect() as c:
        assert Records(c).config()==before and jobs==[tuple(r) for r in c.execute(select(repository.jobs))]
        assert list(c.scalars(select(versions.c.version).order_by(versions.c.version)))==before_versions


@pytest.mark.skipif(not __import__('os').environ.get('PLATFORM_TEST_POSTGRES_URL'),reason='Set PLATFORM_TEST_POSTGRES_URL')
@pytest.mark.parametrize('change',['policy','controller'])
def test_postgres_policy_and_node_cas_and_final_ack_serialize_revocation(tmp_path,monkeypatch,change):
    import importlib,os,threading
    from uuid import uuid4
    from concurrent.futures import ThreadPoolExecutor,TimeoutError
    from sqlalchemy import create_engine
    from platform_backend.modules.vps.repository import Store
    module=importlib.import_module('platform_backend.modules.network.tests.test_egress_discovery')
    admin=create_engine(os.environ['PLATFORM_TEST_POSTGRES_URL']);schema='wg_forward_'+uuid4().hex
    with admin.begin() as c:c.exec_driver_sql('CREATE SCHEMA '+schema)
    url=admin.url.update_query_dict({'options':'-csearch_path='+schema})
    monkeypatch.setattr(module,'Store',lambda _url,key,state_dir:Store(url,key,state_dir))
    fixture=module.system.__wrapped__(tmp_path);release=threading.Event()
    try:
        system=next(fixture);service,w,token,body,policy,a=setup(system)
        def publish(key):
            try:return service.publish(w,body.catalog,{'ru1':body.selections},1,key,2,1)
            except DomainError:return None
        with ThreadPoolExecutor(max_workers=2) as pool:values=list(pool.map(publish,['p-one','p-two']))
        successes=[v for v in values if v];assert len(successes)==1;policy=successes[0]
        def create(key):
            try:return issue(service,w,policy,key=key)
            except DomainError:return None
        with ThreadPoolExecutor(max_workers=2) as pool:values=list(pool.map(create,['one','two']))
        successes=[v for v in values if v];assert len(successes)==1;value=successes[0]
        job=system.store.get_job(value['operationId']);receipt={**service.authorize_job(job).authority,'status':'configured','installedTuples':0}
        entered=threading.Event();changing=threading.Event();original=system.service._catalog_scope
        def checked(scope, connection=None):
            result=original(scope, connection)
            if threading.current_thread().name.startswith('wg-final'):
                entered.set();assert release.wait(5)
            return result
        monkeypatch.setattr(system.service,'_catalog_scope',checked)
        def revoke():
            changing.set()
            if change=='policy':return service.publish(w,body.catalog,{'ru1':{}},2,'revoke',2,1)
            return system.workloads.repository.revoke(w['id'])
        with ThreadPoolExecutor(max_workers=1,thread_name_prefix='wg-final') as final,ThreadPoolExecutor(max_workers=1) as other:
            ack=final.submit(service.acknowledge,job,receipt);assert entered.wait(5)
            negative=other.submit(revoke);assert changing.wait(5)
            try:
                with pytest.raises(TimeoutError):negative.result(.2)
            finally:release.set()
            assert ack.result(5)['receipt']==receipt;negative.result(5)
        with pytest.raises(DomainError):service.authorize_job(job)
    finally:
        release.set();fixture.close()
        with admin.begin() as c:c.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()


def test_expired_view_recovers_existing_receipt_but_cannot_submit_a_new_task(system):
    service,w,_,body,policy,a=setup(system);value=issue(service,w,policy);native=Native(unknown=True)
    with pytest.raises(ReceiptWaitExpired):run(system,service,value,native)
    now=service.clock();service.clock=lambda:now+61
    run(system,service,value,native)
    assert len(native.posts)==len(native.submissions)==1 and service.get(w,value['id'])['confirmed']
    untouched=Native()
    with pytest.raises(DomainError,match='dispatch view expired'):run(system,service,value,untouched)
    assert not untouched.posts and not untouched.submissions
