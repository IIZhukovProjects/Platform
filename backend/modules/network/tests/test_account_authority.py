"""Account eligibility is metadata only, controller-scoped and rechecked at use."""
import json,time
import pytest
from sqlalchemy import insert,update
from pydantic import ValidationError
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.repository import users
from platform_backend.modules.network.account_authority import states,AccountStatesRequest,PATH
from .test_egress_discovery import system,ADMIN,assert_error
from .test_node_operations import request


def account(system,identity='owner',status='active'):
    with system.store.engine.begin() as c:
        c.execute(insert(users).values(id=identity,email=identity+'@example.invalid',login=identity,
            name='Private owner name',status=status,is_admin=False,created_at=time.time(),revision=1))
    return identity


def enable(system):
    body=request(system);config={**system.node_config,'wireguardAccountGuard':True}
    system.service.configure(ADMIN,config,2,'accounts-required')
    body=body.model_copy(update={'revision':3})
    controller,_=system.identity('ru1','svc-vpn')
    return body,controller


def test_scoped_sample_contains_only_requested_opaque_ids_and_active_bits(system):
    account(system);account(system,'disabled','disabled');account(system,'invited','invited')
    controller,_=system.identity('ru1','svc-vpn')
    value=states(system.service,controller,{'subjects':['owner','disabled','invited','unknown']}).model_dump()
    assert set(value)=={'issuedAt','validUntil','generation','items'}
    assert value['validUntil']-value['issuedAt']==15
    assert value['items']==[{'subject':'owner','active':True},{'subject':'disabled','active':False},
                           {'subject':'invited','active':False},{'subject':'unknown','active':False}]
    assert all(v not in json.dumps(value) for v in ('example.invalid','Private owner','platformRole','password','login'))


def test_account_lookup_requires_exact_live_controller_and_catalog_scope(system):
    account(system)
    assert_error('forbidden',lambda:states(system.service,system.workload,{'subjects':['owner']}))
    wrong_host,_=system.identity('source','svc-vpn')
    assert_error('forbidden',lambda:states(system.service,wrong_host,{'subjects':['owner']}))
    controller,_=system.identity('ru1','svc-vpn');system.workloads.repository.revoke(controller['id'])
    assert_error('forbidden',lambda:states(system.service,controller,{'subjects':['owner']}))


@pytest.mark.parametrize('values',[[],['x']*2,['x'+str(i) for i in range(101)],['bad\nsubject'],['x'*257]])
def test_lookup_is_bounded_and_unambiguous(values):
    with pytest.raises(ValidationError):AccountStatesRequest(subjects=values)


def test_sample_deadline_does_not_move_after_database_or_commit_delay(system,monkeypatch):
    from contextlib import contextmanager
    controller,_=system.identity('ru1','svc-vpn');t=[system.service.clock()];system.service.clock=lambda:t[0]
    transaction=system.service.repository.transaction
    @contextmanager
    def slow(*args,**kw):
        with transaction(*args,**kw) as records:yield records
        t[0]+=16
    monkeypatch.setattr(system.service.repository,'transaction',slow)
    assert_error('unavailable',lambda:states(system.service,controller,{'subjects':['unknown']}))


def test_enabled_device_requires_current_active_owner_only_when_guard_enabled(system):
    body,controller=enable(system);account(system)
    assert_error('forbidden',lambda:system.service.submit_node(controller,body,'missing-owner'))
    ident=body.catalog.devices[0].id
    owned=body.model_copy(update={'deviceOwners':{ident:'owner'}})
    operation=system.service.submit_node(controller,owned,'active-owner')
    assert operation['status']=='queued'


@pytest.mark.parametrize('status',['disabled','invited','missing'])
def test_inactive_or_unknown_owner_never_gets_positive_node_authority(system,status):
    body,controller=enable(system)
    if status!='missing':account(system,status=status)
    owned=body.model_copy(update={'deviceOwners':{body.catalog.devices[0].id:'owner'}})
    assert_error('forbidden',lambda:system.service.submit_node(controller,owned,'bad-owner'))


def test_owner_is_rechecked_after_enqueue_before_any_native_dispatch(system):
    body,controller=enable(system);account(system)
    owned=body.model_copy(update={'deviceOwners':{body.catalog.devices[0].id:'owner'}})
    op=system.service.submit_node(controller,owned,'then-disable');job=system.store.claim('test-account-worker',lane='control');assert job['id']==op['operationId']
    with system.store.engine.begin() as c:c.execute(update(users).where(users.c.id=='owner').values(status='disabled',revision=2))
    assert_error('forbidden',lambda:system.service.authorize_node_job(job))
    assert_error('forbidden',lambda:system.service.node_dispatch(job))


def test_denying_catalog_needs_no_positive_owner_or_directory_availability(system):
    import hashlib
    body,controller=enable(system);catalog=body.catalog.model_dump(mode='json',exclude={'policyHash'})
    catalog['devices'][0]['enabled']=False;catalog['policyHash']='sha256:'+hashlib.sha256(json.dumps(catalog,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()).hexdigest()
    from platform_backend.modules.network.egress_contracts import NodeApplyRequest
    denied=NodeApplyRequest.model_validate({**body.model_dump(mode='json'),'catalog':catalog,'selections':{}})
    assert system.service.submit_node(controller,denied,'negative-no-owner')['status']=='queued'


def test_inactive_rollout_preserves_old_request_wire_shape(system):
    body=request(system);assert 'deviceOwners' not in body.model_dump(mode='json')
    controller,_=system.identity('ru1','svc-vpn')
    assert system.service.submit_node(controller,body,'pre-guard')['status']=='queued'


def test_frozen_node_envelope_never_contains_owner_metadata_and_replay_rechecks_account(system):
    body,controller=enable(system);account(system)
    owned=body.model_copy(update={'deviceOwners':{body.catalog.devices[0].id:'owner'}})
    op=system.service.submit_node(controller,owned,'freeze-owner');job=system.store.claim('test-account-worker',lane='control');assert job['id']==op['operationId']
    envelope=system.service.node_dispatch(job)
    assert set(envelope)=={'nodeId','controllerView','catalog','sequence','selections'}
    assert 'deviceOwners' not in envelope and 'owner' not in envelope['catalog']['devices'][0]
    with system.store.engine.begin() as c:c.execute(update(users).where(users.c.id=='owner').values(status='disabled',revision=2))
    assert_error('forbidden',lambda:system.service.node_dispatch(job))


def test_http_account_states_requires_real_workload_authentication(system):
    from fastapi import FastAPI,HTTPException
    from fastapi.exception_handlers import http_exception_handler
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from platform_backend.api.network.egress import create_router
    from platform_backend.api.common.security import install_security
    from platform_backend.api.common.errors import install_domain_errors
    from platform_backend.modules.network.repository import NetworkRepository
    from platform_backend.modules.identity.repository import IdentityRepository
    from platform_backend.modules.identity.service import IdentityService
    account(system);_,authorization=system.identity('ru1','svc-vpn')
    app=FastAPI();app.add_exception_handler(HTTPException,http_exception_handler)
    app.state.observability_workloads=system.workloads;app.state.network_access=SimpleNamespace(repository=NetworkRepository(system.store.engine));app.router.routes.extend(create_router(system.service).routes);install_domain_errors(app)
    install_security(app,IdentityService(IdentityRepository(system.store.engine),system.store.config),system.store,system.store.config,'test-control-token-not-a-secret')
    with TestClient(app) as client:
        anonymous=client.post(PATH,json={'subjects':['owner']});assert anonymous.status_code==401
        wrong=client.post(PATH,json={'subjects':['owner']},headers={'Authorization':system.authorization});assert wrong.status_code==403
        response=client.post(PATH,json={'subjects':['owner']},headers={'Authorization':authorization});assert response.status_code==200
        assert response.headers['cache-control']=='no-store' and response.json()['items']==[{'subject':'owner','active':True}]
        duplicate=client.post(PATH,json={'subjects':['owner','owner']},headers={'Authorization':authorization});assert duplicate.status_code==422


def test_lookup_uses_read_authority_without_nested_pool_acquisition(system,monkeypatch):
    from sqlalchemy import event
    from platform_backend.infrastructure.database import authority_is_read
    account(system);controller,_=system.identity('ru1','svc-vpn');engine=system.store.engine
    old=engine.connect;counts={'active':0,'peak':0};statements=[]
    def connect():
        c=old();counts['active']+=1;counts['peak']=max(counts['peak'],counts['active']);close=c.close
        def release():
            if not c.closed:counts['active']-=1
            return close()
        monkeypatch.setattr(c,'close',release);return c
    def before(c,statement,*args):
        statements.append(statement)
        assert authority_is_read(c)
        assert not any(getattr(statement,v,False) for v in ('is_insert','is_update','is_delete'))
    monkeypatch.setattr(engine,'connect',connect);event.listen(engine,'before_execute',before)
    try:value=states(system.service,controller,{'subjects':['owner']})
    finally:event.remove(engine,'before_execute',before)
    assert value.items[0].active and statements and counts=={'active':0,'peak':1}


def guarded_forward(system):
    from .test_wg_forward_delivery import setup
    broker,controller,_,body,policy,allocations=setup(system)
    system.service.configure(ADMIN,{**system.node_config,'wireguardAccountGuard':True},2,'forward-accounts')
    account(system)
    owners={body.catalog.devices[0].id:'owner'}
    return broker,controller,body,owners


def test_forward_policy_also_requires_current_account_and_hides_owner_metadata_from_native(system):
    broker,controller,body,owners=guarded_forward(system)
    assert_error('forbidden',lambda:broker.publish(controller,body.catalog,{'ru1':body.selections},1,'missing-owner',3,1))
    policy=broker.publish(controller,body.catalog,{'ru1':body.selections},1,'owned-policy',3,1,device_owners=owners)
    result=broker.issue(controller,'ru1',policy['id'],0,'owned-forward',3,1)
    job=system.store.get_job(result['operationId']);command=broker.authorize_job(job).command
    assert command['configuration']['catalog']==body.catalog.model_dump(mode='json')
    assert '_deviceOwners' not in json.dumps(command)
    with system.store.engine.begin() as c:c.execute(update(users).where(users.c.id=='owner').values(status='disabled',revision=2))
    assert_error('forbidden',lambda:broker.authorize_job(job))
    assert_error('forbidden',lambda:broker.issue(controller,'ru1',policy['id'],1,'renew-disabled',3,1))
    assert_error('forbidden',lambda:broker.publish(controller,body.catalog,{'ru1':body.selections},2,'republish-disabled',3,1,device_owners=owners))


def test_negative_forward_policy_is_available_without_active_owner(system):
    import hashlib
    broker,controller,body,owners=guarded_forward(system)
    with system.store.engine.begin() as c:c.execute(update(users).where(users.c.id=='owner').values(status='disabled'))
    catalog=body.catalog.model_dump(mode='json',exclude={'policyHash'});catalog['devices'][0]['enabled']=False
    catalog['revision']+=1;catalog['devices'][0]['revision']=catalog['revision']
    catalog['policyHash']='sha256:'+hashlib.sha256(json.dumps(catalog,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()).hexdigest()
    value=broker.publish(controller,catalog,{'ru1':{}},1,'deny-owner',3,1,device_owners=owners)
    issued=broker.issue(controller,'ru1',value['id'],0,'deny-forward',3,1)
    assert broker.authorize_job(system.store.get_job(issued['operationId'])).command['grant']['paths']==[]


def test_peer_catalog_must_use_the_same_owner_map_as_forwarding(system):
    broker,controller,body,owners=guarded_forward(system)
    broker.publish(controller,body.catalog,{'ru1':body.selections},1,'owned-policy',3,1,device_owners=owners)
    account(system,'another-active')
    changed=body.model_copy(update={'revision':3,'deviceOwners':{body.catalog.devices[0].id:'another-active'}})
    assert_error('conflict',lambda:system.service.submit_node(controller,changed,'changed-owner'))
    original=body.model_copy(update={'revision':3,'deviceOwners':owners})
    assert system.service.submit_node(controller,original,'same-owner')['status']=='queued'



def test_inactive_account_flag_preserves_legacy_controller_configuration(system):
    from platform_backend.modules.network.egress_contracts import ControllerConfiguration
    controller,_=system.identity('ru1','svc-vpn')
    raw=system.service.controller_configuration(controller,verification_proxy_ids=[])
    assert 'wireguardAccountGuard' not in raw['configuration']
    typed=ControllerConfiguration.model_validate(raw).model_dump(mode='json')
    assert typed['configuration']==raw['configuration']
    from platform_backend.modules.network.relay_delivery import RelayDelivery
    with system.service.repository.transaction(read_authority=True) as records:
        assert RelayDelivery(system.service).refreshed_view(records.connection,typed)['configuration']==raw['configuration']


@pytest.mark.skipif(not __import__('os').environ.get('PLATFORM_TEST_POSTGRES_URL'),reason='Set PLATFORM_TEST_POSTGRES_URL')
def test_postgres_owner_authorization_linearizes_with_account_disable():
    import os,threading
    from concurrent.futures import ThreadPoolExecutor,TimeoutError
    from uuid import uuid4
    from sqlalchemy import create_engine
    from platform_backend.modules.network.account_authority import active_accounts
    admin=create_engine(os.environ['PLATFORM_TEST_POSTGRES_URL'])
    schema='vpn_owner_'+uuid4().hex;engine=None
    with admin.begin() as c:c.exec_driver_sql('CREATE SCHEMA '+schema)
    try:
        engine=create_engine(admin.url.update_query_dict({'options':'-csearch_path='+schema}),pool_size=2,max_overflow=0)
        with engine.begin() as c:
            users.create(c)
            c.execute(insert(users).values(id='owner',name='QA',status='active',created_at=time.time()))
        started=threading.Event()
        def disable():
            with engine.begin() as c:
                started.set()
                c.execute(update(users).where(users.c.id=='owner').values(status='disabled'))
        with ThreadPoolExecutor(max_workers=1) as pool:
            with engine.begin() as c:
                assert active_accounts(c,['owner'],lock=True)=={'owner'}
                future=pool.submit(disable);assert started.wait(3)
                with pytest.raises(TimeoutError):future.result(timeout=.1)
            future.result(timeout=3)
        with engine.begin() as c:assert active_accounts(c,['owner'],lock=True)==set()
    finally:
        if engine:engine.dispose()
        with admin.begin() as c:c.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()


@pytest.mark.skipif(not __import__('os').environ.get('PLATFORM_TEST_POSTGRES_URL'),reason='Set PLATFORM_TEST_POSTGRES_URL')
@pytest.mark.parametrize('scenario',[
    'test_owner_is_rechecked_after_enqueue_before_any_native_dispatch',
    'test_frozen_node_envelope_never_contains_owner_metadata_and_replay_rechecks_account',
    'test_forward_policy_also_requires_current_account_and_hides_owner_metadata_from_native',
    'test_negative_forward_policy_is_available_without_active_owner',
    'test_new_sample_is_issued_after_locked_account_read_not_before_authority_wait',
    'test_account_change_before_final_locked_read_is_not_reported_active',
])
def test_postgres_full_owner_guard_flows(tmp_path,monkeypatch,scenario):
    import os,importlib
    from uuid import uuid4
    from sqlalchemy import create_engine
    from platform_backend.modules.vps.repository import Store
    module=importlib.import_module('platform_backend.modules.network.tests.test_egress_discovery')
    admin=create_engine(os.environ['PLATFORM_TEST_POSTGRES_URL']);schema='vpn_owner_flow_'+uuid4().hex
    with admin.begin() as c:c.exec_driver_sql('CREATE SCHEMA '+schema)
    url=admin.url.update_query_dict({'options':'-csearch_path='+schema})
    monkeypatch.setattr(module,'Store',lambda _url,key,state_dir:Store(url,key,state_dir))
    fixture=module.system.__wrapped__(tmp_path)
    try:
        value=next(fixture)
        if scenario.startswith(('test_new_sample_','test_account_change_')):globals()[scenario](value,monkeypatch)
        else:globals()[scenario](value)
    finally:
        fixture.close()
        with admin.begin() as c:c.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()


def test_new_sample_is_issued_after_locked_account_read_not_before_authority_wait(system,monkeypatch):
    import platform_backend.modules.network.account_authority as module
    account(system);controller,_=system.identity('ru1','svc-vpn');clock=[system.service.clock()];origin=clock[0]
    system.service.clock=lambda:clock[0];original=module.active_accounts;seen=[]
    def delayed(connection,subjects,*,lock=False):
        seen.append(lock);result=original(connection,subjects,lock=lock)
        clock[0]+=20 # Current account row remains locked through this wait.
        return result
    monkeypatch.setattr(module,'active_accounts',delayed)
    value=states(system.service,controller,{'subjects':['owner','unknown']})
    assert seen==[True] and value.issuedAt==origin+20 and value.validUntil==origin+35
    assert [(v.subject,v.active) for v in value.items]==[('owner',True),('unknown',False)]


def test_account_change_before_final_locked_read_is_not_reported_active(system,monkeypatch):
    import platform_backend.modules.network.account_authority as module
    if system.store.engine.dialect.name!='postgresql':pytest.skip('Concurrent committed read requires PostgreSQL MVCC')
    account(system,'independent-account');controller,_=system.identity('ru1','svc-vpn');original=module.active_accounts
    def disable_before_read(connection,subjects,*,lock=False):
        # Simulate the concurrently committed status visible to the final read.
        with system.store.engine.begin() as writer:writer.execute(update(users).where(users.c.id=='independent-account').values(status='disabled'))
        return original(connection,subjects,lock=lock)
    monkeypatch.setattr(module,'active_accounts',disable_before_read)
    value=states(system.service,controller,{'subjects':['independent-account']})
    assert value.items[0].active is False and value.validUntil-value.issuedAt==15
