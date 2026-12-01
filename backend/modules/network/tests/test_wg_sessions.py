"""Real storage/auth/queue/worker session delivery, controlled native receipts."""
from copy import deepcopy
import json
import time
import httpx
import pytest
from pydantic import ValidationError

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import ReceiptWaitExpired
from platform_backend.modules.network.wg_sessions import SessionOperations,ReadRequest,PATH
from platform_vps_worker.wg_sessions import read_sessions
from .test_egress_discovery import system,assert_error
from .test_node_operations import request as node_request,Agent,Missing


def request(system):
    peer=node_request(system)
    return ReadRequest(nodeId=peer.nodeId,revision=peer.revision,generation=peer.generation,sequence=1,
        deviceRevision=peer.catalog.revision,devicePolicyHash=peer.catalog.policyHash)


class SessionsAgent(Agent):
    def __init__(self):super().__init__();self.ambiguous=False;self.private=False
    def request(self,method,path,body=None):
        if path.endswith('/capabilities'):
            return {'version':1,'features':['internet-wg-sessions-v1'] if self.feature else []}
        if method=='GET':
            if path.split('/')[-1] not in self.tasks:raise Missing()
            return self.tasks[path.split('/')[-1]]
        self.posts.append(body);p=json.loads(body['payload']);v=p['controllerView']
        assert 'catalog' not in p and 'selections' not in p
        assert body['action']=='internet-wg-sessions'
        frame=dict(protocol='wireguard-sessions-v1',epoch=p['resumeEpoch'] or 'a'*32,
            observedAt=v['issuedAt'],fromCursor=p['afterCursor'],throughCursor=p['afterCursor'],more=False,events=[])
        receipt=dict(nodeId=p['nodeId'],generation=v['configuration']['ownerGeneration'],revision=v['revision'],
            sequence=p['sequence'],deviceRevision=p['deviceRevision'],devicePolicyHash=p['devicePolicyHash'],
            validUntil=v['validUntil'],reset=p['resumeEpoch'] is None,samplingPaused=False,page=frame)
        if self.private:receipt['privateKey']='controlled-never-export'
        result=dict(taskId=body['taskId'],status='succeeded',result=receipt);self.tasks[body['taskId']]=result
        if self.ambiguous:self.ambiguous=False;raise httpx.ReadTimeout('controlled ambiguous result')
        return result


def queued(system):
    body=request(system);controller,_=system.identity(host='ru1',service_id='svc-vpn')
    service=SessionOperations(system.service);created=service.submit(controller,body,'session-1')
    job=system.store.claim('session-worker',lane='control');assert job['id']==created['operationId']
    return body,controller,service,job


def test_scoped_idempotent_request_and_fresh_current_assignment(system):
    body=request(system);controller,_=system.identity(host='ru1',service_id='svc-vpn');service=SessionOperations(system.service)
    first=service.submit(controller,body,'session-1')
    assert service.submit(controller,body,'session-1')['operationId']==first['operationId']
    assert_error('forbidden',lambda:service.submit(system.workload,body,'unassigned'))
    replica,_=system.identity(service_id='svc-vpn')
    assert_error('forbidden',lambda:service.submit(replica,body,'wrong-host'))
    assert_error('forbidden',lambda:service.submit(controller,body.model_copy(update={'nodeId':'ru2'}),'wrong-ingress'))
    assert_error('conflict',lambda:service.submit(controller,body.model_copy(update={'sequence':2}),'session-1'))
    for change in ({'argv':['sh']},{'sequence':True},{'afterCursor':1},{'limit':33},{'deviceRevision':False}):
        with pytest.raises(ValidationError):ReadRequest.model_validate({**body.model_dump(),**change})


def test_frozen_dispatch_native_id_fence_and_receipt_replay(system):
    body,controller,service,job=queued(system);agent=SessionsAgent()
    first=read_sessions(system.store,job,service=system.service,client_factory=lambda node:agent)
    with system.service.repository.transaction() as records:before=records.dispatch(job['id'])
    assert read_sessions(system.store,job,service=system.service,client_factory=lambda node:agent)==first
    assert len(agent.posts)==1 and system.key not in agent.posts[0]['payload']
    assert agent.posts[0]['instanceId'].startswith('internet-wg-sessions-') and len(agent.posts[0]['instanceId'])<=90
    assert agent.posts[0]['fence']==(1<<64)+(body.revision<<32)+1
    with system.service.repository.transaction() as records:assert records.dispatch(job['id'])==before
    system.store.finish(job,'succeeded',first)
    assert service.operation(controller,job['id'])['result']==first['receipt']
    assert agent.closed


def test_unknown_post_result_is_recovered_by_same_native_task(system):
    _,_,_,job=queued(system);agent=SessionsAgent();agent.ambiguous=True
    with pytest.raises(ReceiptWaitExpired):read_sessions(system.store,job,service=system.service,client_factory=lambda node:agent)
    value=read_sessions(system.store,job,service=system.service,client_factory=lambda node:agent)
    assert value['receipt']['reset'] and len(agent.posts)==1


def test_revocation_capability_and_expiry_have_no_external_fallback(system):
    _,controller,service,job=queued(system);agent=SessionsAgent();agent.feature=False
    assert_error('unavailable',lambda:read_sessions(system.store,job,service=system.service,client_factory=lambda node:agent))
    assert not agent.posts
    agent.feature=True
    frozen=service.dispatch(job);system.service.clock=lambda:frozen['controllerView']['validUntil']+1
    assert_error('unavailable',lambda:read_sessions(system.store,job,service=system.service,client_factory=lambda node:agent))
    assert not agent.posts
    system.workloads.repository.revoke(controller['id'])
    assert_error('forbidden',lambda:read_sessions(system.store,job,service=system.service,client_factory=lambda node:agent))
    forged={**job,'actor_user_id':'some-user'}
    assert_error('forbidden',lambda:service.authorize_job(forged))


def test_private_malformed_native_receipt_is_rejected_without_input_error_leak(system):
    _,_,_,job=queued(system);agent=SessionsAgent();agent.private=True
    with pytest.raises(DomainError) as error:read_sessions(system.store,job,service=system.service,client_factory=lambda node:agent)
    assert 'controlled-never-export' not in str(error.value) and 'privateKey' not in str(error.value)


def test_http_requires_actual_controller_workload_and_limits_operation_scope(system):
    from types import SimpleNamespace
    from fastapi import FastAPI,HTTPException
    from fastapi.exception_handlers import http_exception_handler
    from fastapi.testclient import TestClient
    from platform_backend.api.network.egress import create_router
    from platform_backend.api.common.security import install_security
    from platform_backend.api.common.errors import install_domain_errors
    from platform_backend.modules.network.repository import NetworkRepository
    from platform_backend.modules.identity.repository import IdentityRepository
    from platform_backend.modules.identity.service import IdentityService
    body=request(system);controller,token=system.identity(host='ru1',service_id='svc-vpn')
    _,replica=system.identity(service_id='svc-vpn')
    app=FastAPI();app.add_exception_handler(HTTPException,http_exception_handler)
    app.state.observability_workloads=system.workloads
    app.state.network_access=SimpleNamespace(repository=NetworkRepository(system.store.engine))
    app.router.routes.extend(create_router(system.service).routes);install_domain_errors(app)
    identity=IdentityService(IdentityRepository(system.store.engine),system.store.config)
    install_security(app,identity,system.store,system.store.config,'test-control-token-not-a-secret')
    with TestClient(app) as client:
        assert client.post(PATH,json=body.model_dump(),headers={'Idempotency-Key':'http-sessions'}).status_code==401
        headers={'Authorization':token,'Idempotency-Key':'http-sessions'}
        made=client.post(PATH,json=body.model_dump(),headers=headers);assert made.status_code==202,made.text
        op=made.json()['operationId']
        read=client.get(PATH+'/'+op,headers=headers)
        assert read.status_code==200 and read.headers['cache-control']=='no-store'
        assert client.get(PATH+'/'+op,headers={'Authorization':replica}).status_code==403
        assert client.get(PATH+'/not-found',headers=headers).status_code==404


def test_completed_idempotent_post_contains_receipt_after_lost_first_response(system):
    body,controller,service,job=queued(system);agent=SessionsAgent()
    result=read_sessions(system.store,job,service=system.service,client_factory=lambda node:agent)
    system.store.finish(job,'succeeded',result)
    replay=service.submit(controller,body,'session-1')
    assert replay['operationId']==job['id'] and replay['status']=='succeeded'
    assert replay['result']==result['receipt'] and len(agent.posts)==1
