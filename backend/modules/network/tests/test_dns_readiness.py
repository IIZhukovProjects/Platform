from copy import deepcopy
import json,time
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.network.egress_contracts import NodeApplyRequest
from platform_backend.modules.network.tests.test_egress_discovery import system,ADMIN
from platform_backend.modules.network.tests.test_node_operations import request,Agent
from platform_vps_worker.internet_nodes import apply_node

def dns_proof(payload,now):
    from hashlib import sha256
    from platform_backend.modules.network.dns_receipt import request_digest,PROTOCOL
    ingress=next(i for i in payload['controllerView']['configuration']['ingresses'] if i['vpsId']==payload['nodeId'])
    node=payload['nodeId'];interface=ingress['interface'];view=payload['controllerView']
    return dict(protocol=PROTOCOL,nodeId=node,interface=interface,componentId=sha256((node+':'+interface).encode()).hexdigest()[:24],
        requestHash=request_digest(payload),generation=view['configuration']['ownerGeneration'],revision=view['revision'],sequence=payload['sequence'],
        checkedAt=now,validUntil=now+60,boundSockets=2*len(ingress['serverAddresses']),
        metrics=dict(requestsTotal=0,answersTotal=0,failedTotal=0,inflight=0))

def queued_direct(system):
    body=request(system);config=deepcopy(system.node_config)
    config['wireguardDirectProfiles']=[dict(id='ru',domains=['tbank.ru'])]
    config['ingresses'][0]['directProfileId']='ru'
    system.service.configure(ADMIN,config,2,'direct-node')
    body=body.model_copy(update={'revision':3})
    controller,_=system.identity(host='ru1',service_id='svc-vpn')
    operation=system.service.submit_node(controller,body,'direct-node-1')
    return body,controller,system.store.claim('dns-worker',lane='control')


class DNSAgent(Agent):
    def __init__(self,*,feature=True,mutation=None):super().__init__();self.dns_feature=feature;self.mutation=mutation
    def request(self,method,path,body=None):
        result=super().request(method,path,body)
        if path.endswith('/capabilities'):
            if self.dns_feature:result['features'].append('internet-wg-dns-v1')
        elif method=='POST':
            payload=json.loads(body['payload']);proof=dns_proof(payload,time.time())
            if self.mutation=='hash':proof['requestHash']='sha256:'+'a'*64
            elif self.mutation=='version':proof['sequence']+=1
            elif self.mutation=='interface':proof['interface']='wg-other'
            if self.mutation!='missing':result['result']['gatewayDNS']=proof
        return result


def test_direct_policy_rejects_old_agent_before_submit(system):
    body,controller,job=queued_direct(system);agent=DNSAgent(feature=False)
    with pytest.raises(DomainError,match='gateway DNS capability'):
        apply_node(system.store,job,service=system.service,client_factory=lambda node:agent)
    assert not agent.posts


@pytest.mark.parametrize('mutation',('hash','version','interface','missing'))
def test_worker_rejects_dns_proof_not_bound_to_current_dispatch(system,mutation):
    body,controller,job=queued_direct(system);agent=DNSAgent(mutation=mutation)
    with pytest.raises(ValueError):apply_node(system.store,job,service=system.service,client_factory=lambda node:agent)


def confirmed(system):
    body,controller,job=queued_direct(system)
    result=apply_node(system.store,job,service=system.service,client_factory=lambda node:DNSAgent())
    assert system.store.finish(job,'succeeded',result)
    receipt=result['receipt'];now=system.service.clock()
    observation=dict(vpsId='ru1',revision=3,generation=1,sequence=100,validUntil=now+20,ready=True,readyExits=[],ipFamilies=[],
        deviceRevision=receipt['deviceRevision'],devicePolicyHash=receipt['devicePolicyHash'],deviceValidUntil=now+20,
        gatewayDNS=receipt['gatewayDNS'],gatewayDNSOperationId=job['id'])
    return body,controller,job,observation


def test_report_requires_exact_successful_durable_dns_operation(system):
    body,controller,job,observation=confirmed(system)
    assert system.service.report([observation],workload=controller)['accepted']==1
    tampered=deepcopy(observation);tampered['sequence']+=1;tampered['gatewayDNS']['metrics']['requestsTotal']=1
    with pytest.raises(DomainError,match='confirmed gateway DNS'):
        system.service.report([tampered],workload=controller)


def test_new_pending_node_operation_prevents_old_dns_proof_fallback(system):
    body,controller,job,observation=confirmed(system)
    system.service.submit_node(controller,body.model_copy(update={'sequence':2}),'direct-node-2')
    with pytest.raises(DomainError,match='confirmed gateway DNS'):
        system.service.report([observation],workload=controller)


def test_read_projection_fences_already_published_dns_after_new_pending_job(system):
    body,controller,job,observation=confirmed(system)
    system.service.report([observation],workload=controller)
    before=next(o for o in system.service.application_configuration(controller)['observations'] if o['vpsId']=='ru1')
    assert before['gatewayDNS']==observation['gatewayDNS']
    system.service.submit_node(controller,body.model_copy(update={'sequence':2}),'direct-node-next')
    after=next(o for o in system.service.application_configuration(controller)['observations'] if o['vpsId']=='ru1')
    assert after['gatewayDNS'] is None and after['deviceRevision']==0
    with system.service.repository.transaction() as records:
        stored=next(o for o in records.nodes() if o['vpsId']=='ru1')
    assert stored['gatewayDNS']==observation['gatewayDNS']


def test_old_non_direct_receipt_keeps_its_http_shape_without_new_null_field():
    from platform_backend.modules.network.egress_contracts import NodeApplyReceipt,NodeOperation
    old=dict(nodeId='ru1',revision=1,generation=1,deviceRevision=1,devicePolicyHash='hash',peers=0,validUntil=1000)
    model=NodeApplyReceipt.model_validate(old)
    assert 'gatewayDNS' not in model.model_dump()
    operation=NodeOperation(operationId='operation',status='succeeded',revision=1,result=model)
    assert 'gatewayDNS' not in operation.model_dump()['result']


def test_read_projection_fences_changed_ingress_region(system):
    from platform_backend.modules.vps.repository import hosts
    from sqlalchemy import update
    body,controller,job,observation=confirmed(system)
    system.service.report([observation],workload=controller)
    host=system.store.host('ru1');public=json.loads(host['public']);public['labels']['region']='DE'
    with system.store.engine.begin() as connection:
        connection.execute(update(hosts).where(hosts.c.id=='ru1').values(public=json.dumps(public)))
    after=next(o for o in system.service.application_configuration(controller)['observations'] if o['vpsId']=='ru1')
    assert after['gatewayDNS'] is None and after['deviceRevision']==0
