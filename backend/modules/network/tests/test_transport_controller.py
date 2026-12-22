"""Live instance-scoped app delegation, queue provenance and revocation at ACK."""
import json
import pytest
from sqlalchemy import select,update
from fastapi.testclient import TestClient
from platform_backend.common.errors import DomainError
from platform_backend.modules.network.transport_controller import ControllerTransports,PATH
from platform_backend.modules.network.transport_delivery import batches
from platform_backend.modules.network.egress_contracts import InternetConfiguration
from platform_backend.modules.observability.repository import workload_identities
from platform_vps_worker.transport import dispatch_transport
from .test_transport_delivery import setup,Native,apply_all,jobs,CONTROL
from .test_transport_credentials import system
from .test_egress_discovery import ADMIN


def controller(system):
    _,a=setup(system)
    workload,authorization=system.identity('ru1','svc-vpn')
    service=ControllerTransports(system.service)
    return service,a,workload,authorization


def issue(service,a,workload,key='one',expected=0):
    return service.issue(workload,a['id'],a['incarnation'],expected,key,1,1)


def test_assigned_controller_provisions_probes_and_withdraws_without_operator_token_or_keys(system):
    c,a,w,_=controller(system);one=issue(c,a,w)
    assert issue(c,a,w)==one
    native=Native(c.delivery);apply_all(system,c.delivery,one,native)
    probe=c.status(w,one['id'],probe_key='health');apply_all(system,c.delivery,probe,native,True)
    assert c.status(w,one['id'])['healthyUntil'] is not None
    for job in jobs(system,one)+jobs(system,probe,True):
        body=json.loads(job['input']);assert body['controller']['workloadId']==w['id']
        assert body['controller']['instanceId']=='instance-'+w['id']
        assert job['actor_user_id'] is None
        assert set(body)=={'batchId','nodeId','probeId','controller'}
    negative=c.issue(w,a['id'],1,1,'stop',1,1,operation='withdraw')
    apply_all(system,c.delivery,negative,native)
    assert c.status(w,negative['id'])['confirmed']
    public=json.dumps([one,probe,negative])
    assert 'PRIVATE KEY' not in public and 'carrierKey' not in public


@pytest.mark.parametrize('identity',[('source','svc-ai',True),('ru2','svc-vpn',True),('ru1','svc-vpn',False)])
def test_wrong_service_host_or_unbound_instance_cannot_enqueue(system,identity):
    c,a,_,_=controller(system)
    w,_=system.identity(identity[0],identity[1],bound=identity[2])
    with pytest.raises(DomainError):issue(c,a,w)
    with system.store.engine.connect() as connection:assert connection.execute(select(batches)).first() is None


def test_stale_config_and_other_controller_cannot_use_batches_or_probe_keys(system):
    c,a,w,_=controller(system)
    with pytest.raises(DomainError,match='stale'):c.issue(w,a['id'],1,0,'old',2,1)
    one=issue(c,a,w);other,_=system.identity('ru1','svc-vpn')
    with pytest.raises(DomainError,match='another controller'):c.status(other,one['id'])
    with pytest.raises(DomainError,match='another controller'):c.status(other,one['id'],probe_key='steal')
    operator=c.delivery.issue(CONTROL,a['id'],1,1,'operator')
    with pytest.raises(DomainError):c.status(w,operator['id'])


@pytest.mark.parametrize('stage',['before','capability','receipt'])
def test_workload_revoke_prevents_next_http_and_final_ack(system,stage):
    c,a,w,_=controller(system);one=issue(c,a,w);job=jobs(system,one)[0]
    def revoke():system.workloads.repository.revoke(w['id'])
    if stage=='before':revoke()
    def after(actual,node):
        if actual==stage:revoke()
    native=Native(c.delivery,after=after)
    with pytest.raises(DomainError):dispatch_transport(system.store,job,service=c.delivery,client_factory=native.factory)
    if stage!='receipt':assert not native.posts
    with system.store.engine.connect() as connection:assert connection.scalar(select(batches.c.acks))=='{}'


def test_controller_assignment_change_invalidates_persisted_queue_and_current_health(system):
    c,a,w,_=controller(system);one=issue(c,a,w);native=Native(c.delivery)
    apply_all(system,c.delivery,one,native)
    probe=c.status(w,one['id'],probe_key='health');apply_all(system,c.delivery,probe,native,True)
    assert c.delivery.get(CONTROL,one['id'])['healthyUntil'] is not None
    config=InternetConfiguration.model_validate(system.config).model_dump(mode='json')
    config['controller']['vpsId']='ru2'
    system.service.configure(ADMIN,config,1,'move-controller')
    assert c.delivery.get(CONTROL,one['id'])['healthyUntil'] is None
    with pytest.raises(DomainError):c.status(w,one['id'])
    with pytest.raises(DomainError):c.delivery.authorize_job(jobs(system,one)[0],read_keys=True)


def test_real_api_uses_workload_auth_rejects_control_token_and_does_not_export_keys(system,monkeypatch):
    c,a,w,authorization=controller(system)
    from platform_backend.app import create_app
    # Use the real application router/middleware with the fixture's trusted catalog.
    app=create_app(system.store,'operator-test-token')
    monkeypatch.setattr(app.state.internet_egress,'catalog',system.service.catalog)
    body={'expectedIncarnation':1,'revision':1,'generation':1,'ttlSeconds':120}
    path=PATH+'/links/'+a['id']+'/deliveries'
    headers={'Authorization':authorization,'Idempotency-Key':'api','If-Match':'0'}
    with TestClient(app,client=('127.0.0.1',50000)) as http:
        response=http.post(path,headers=headers,json=body)
        assert response.status_code==202,response.text
        assert response.headers['Cache-Control']=='no-store'
        one=response.json();assert one['sequence']==1 and 'carrierKey' not in response.text
        assert http.get(PATH+'/deliveries/'+one['id'],headers={'Authorization':authorization}).status_code==200
        assert one['issuedAt']<one['expiresAt']
        assert all(o['operationStatus']=='queued' for o in one['operations'])
        from platform_backend.modules.vps import repository
        failed=one['operations'][0]['operationId']
        with system.store.engine.begin() as connection:
            connection.execute(update(repository.jobs).where(repository.jobs.c.id==failed).values(status='needs_attention'))
        inventory=http.get(PATH,headers={'Authorization':authorization})
        assert inventory.status_code==200
        current=next(item['delivery'] for item in inventory.json()['links'] if item['allocation']['id']==a['id'])
        assert current['issuedAt']==one['issuedAt']
        assert {o['operationId']:o['operationStatus'] for o in current['operations']}[failed]=='needs_attention'
        assert all(o['failureConfirmed'] is False for o in current['operations'])
        from platform_backend.modules.network.transport_delivery import NATIVE_FAILURE_CODE
        with system.store.engine.begin() as connection:
            connection.execute(update(repository.jobs).where(repository.jobs.c.id==failed).values(error=NATIVE_FAILURE_CODE))
        inventory=http.get(PATH,headers={'Authorization':authorization})
        current=next(item['delivery'] for item in inventory.json()['links'] if item['allocation']['id']==a['id'])
        assert next(o for o in current['operations'] if o['operationId']==failed)['failureConfirmed'] is True
        assert http.post(path,headers={**headers,'Authorization':'Bearer operator-test-token'},json=body).status_code==401
        assert http.post(path,headers={'Idempotency-Key':'none','If-Match':'1'},json=body).status_code==401
        assert http.post(path,headers={**headers,'Idempotency-Key':'bad'},json={**body,'privateKey':'forbidden'}).status_code==422


def test_inventory_exposes_shared_floor_but_not_other_instance_batches(system):
    c,a,w,_=controller(system)
    initial=c.inventory(w);assert initial['links'] and all(item['sequence']==0 for item in initial['links'])
    one=issue(c,a,w)
    own=next(item for item in c.inventory(w)['links'] if item['allocation']['id']==a['id'])
    assert own['sequence']==1 and own['delivery']['id']==one['id']
    other,_=system.identity('ru1','svc-vpn')
    foreign=next(item for item in c.inventory(other)['links'] if item['allocation']['id']==a['id'])
    assert foreign['sequence']==1 and foreign['delivery'] is None
    two=issue(c,a,other,key='takeover',expected=1)
    assert two['sequence']==2
    with pytest.raises(DomainError):c.delivery.authorize_job(jobs(system,one)[0])


def test_inventory_carries_durable_deny_even_when_batch_is_owned_by_an_operator(system):
    c,a,w,_=controller(system)
    c.delivery.issue(CONTROL,a['id'],1,0,'operator-deny',operation='withdraw')
    item=next(item for item in c.inventory(w)['links'] if item['allocation']['id']==a['id'])
    assert item['denied'] and item['delivery'] is None and item['sequence']==1


@pytest.mark.parametrize('case,expected', [
    ('reboot', True), ('older-boot', False), ('stale-sample', False),
    ('wrong-agent', False), ('pending-configure', False), ('fresh-proof', False),
])
def test_inventory_only_requests_reissue_for_fresh_boot_after_transport_grant(system, case, expected):
    from platform_backend.modules.vps.repository import hosts, jobs as queue
    from platform_backend.modules.vps.state_repository import agents

    c, allocation, workload, _ = controller(system)
    t0 = c.delivery.clock()
    one = issue(c, allocation, workload)
    apply_all(system, c.delivery, one, Native(c.delivery))
    now = t0 + 15
    c.service.clock = c.delivery.clock = lambda: now
    if case == 'fresh-proof':
        probe = c.status(workload, one['id'], probe_key='after-boot')
        apply_all(system, c.delivery, probe, Native(c.delivery), True)
    with system.store.engine.begin() as conn:
        state = conn.execute(select(agents).where(agents.c.host_id == 'de')).mappings().one()
        for task in one['operations']:
            status = 'running' if case == 'pending-configure' and task['nodeId'] == 'de' else 'succeeded'
            conn.execute(update(queue).where(queue.c.id == task['operationId']).values(status=status))
        boot = t0 - 20 if case == 'older-boot' else t0 + 5
        seen = now - 121 if case == 'stale-sample' else now
        if case == 'stale-sample':
            c.service.clock = c.delivery.clock = lambda: now + 130
            seen = now
        agent = 'different-agent' if case == 'wrong-agent' else state['remote_identity']
        observation = {'bootedAt': boot, 'observedAt': seen,
                       'agent': {'identity': agent, 'version': state['observed_version']}}
        conn.execute(update(hosts).where(hosts.c.id == 'de').values(observation=json.dumps(observation)))
    item = next(i for i in c.inventory(workload)['links'] if i['allocation']['id'] == allocation['id'])
    assert item['delivery'].get('rebootRequiresReissue', False) is expected
    assert 'bootedAt' not in item['delivery']
