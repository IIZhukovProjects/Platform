"""Full worker inspection dispatch must coexist with enrolled-agent authority reads."""
from concurrent.futures import ThreadPoolExecutor
import json,time
import pytest
from sqlalchemy import select,update,delete
from platform_backend.modules.vps.repository import jobs
from platform_backend.modules.vps.state_repository import agents
from platform_vps_worker import worker
from platform_vps_worker import dispatch as registry
from .test_receipt_transactions import postgres_system
from . import test_transport_delivery as transport
from . import test_relay_delivery as relay


def inspection(system,kind):
    if kind=='transport':
        broker,a=transport.setup(system);issued=broker.issue(transport.CONTROL,a['id'],1,0,'worker-startup')
        native=transport.Native(broker);transport.apply_all(system,broker,issued,native)
        probe=broker.probe(transport.CONTROL,issued['id'],'worker-startup-probe')
        ident=next(o['operationId'] for o in probe['probe']['operations'] if o['nodeId']=='ru1')
        dispatch=lambda job:transport.dispatch_transport(system.store,job,service=broker,client_factory=native.factory,pause=lambda _:None)
        native.posts.clear()
    else:
        broker,_,w=relay.setup(system);issued=broker.issue(w,'ru1','proxy',None,0,'worker-startup')
        native=relay.Native(broker);relay.run(system,broker,issued,native)
        probe=broker.probe(w,issued['id'],'worker-startup-probe');ident=probe['probe']['operationId']
        dispatch=lambda job:relay.dispatch_relay(system.store,job,service=broker,client_factory=native.factory,pause=lambda _:None)
        native.posts.clear()
    with system.store.engine.begin() as c:
        c.execute(update(jobs).where(jobs.c.id==ident).values(status='running',owner='startup-worker',fence=1,lease_until=time.time()+90))
    return system.store.get_job(ident),dispatch,native


@pytest.mark.parametrize('kind',['transport','relay'])
def test_worker_can_inspect_with_existing_agent_shared_authority(postgres_system,monkeypatch,kind):
    system=postgres_system;job,dispatch,native=inspection(system,kind)
    monkeypatch.setattr(registry,'dispatch_transport' if kind=='transport' else 'dispatch_relay',lambda store,current:dispatch(current))
    with system.store.engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.execute(select(agents).where(agents.c.host_id=='ru1').with_for_update(read=True)).one()
        future=pool.submit(worker._execute,system.store,job,None)
        try:assert future.result(2) is True
        finally:reader.rollback()
        future.result(5)
    assert system.store.get_job(job['id'])['status']=='succeeded'
    assert len(native.posts)==1 and json.loads(native.posts[0]['payload'])['operation']=='inspect'


@pytest.mark.parametrize('kind',['transport','relay'])
@pytest.mark.parametrize('change',['revoked-agent','forged-probe','missing-agent'])
def test_inspection_startup_does_not_replace_typed_current_authorization(postgres_system,monkeypatch,kind,change):
    system=postgres_system;job,dispatch,native=inspection(system,kind)
    with system.store.engine.begin() as c:
        if change=='revoked-agent':c.execute(update(agents).where(agents.c.host_id=='ru1').values(desired_status='revoked'))
        elif change=='missing-agent':c.execute(delete(agents).where(agents.c.host_id=='ru1'))
        else:
            body=json.loads(job['input']);body['probeId']='not-a-stored-probe'
            c.execute(update(jobs).where(jobs.c.id==job['id']).values(input=json.dumps(body)))
    job=system.store.get_job(job['id']);monkeypatch.setattr(registry,'dispatch_transport' if kind=='transport' else 'dispatch_relay',lambda store,current:dispatch(current))
    with system.store.engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.execute(select(agents).where(agents.c.host_id=='ru1').with_for_update(read=True)).all()
        future=pool.submit(worker._execute,system.store,job,None)
        try:assert future.result(2) is True
        finally:reader.rollback()
        future.result(5)
    assert system.store.get_job(job['id'])['status']=='needs_attention'
    assert native.posts==[]

    if change=='missing-agent':
        with system.store.engine.connect() as c:
            assert c.execute(select(agents.c.id).where(agents.c.host_id=='ru1')).first() is None


def configured_job(system,kind):
    if kind=='transport':
        service,a=transport.setup(system)
        issued=service.issue(transport.CONTROL,a['id'],1,0,'typed-startup')
        ident=next(o['operationId'] for o in issued['operations'] if o['nodeId']=='ru1')
        native=transport.Native(service)
        handler=lambda store,job:transport.dispatch_transport(store,job,service=service,client_factory=native.factory,pause=lambda _:None)
        name='dispatch_transport'
    elif kind=='relay':
        service,_,w=relay.setup(system)
        issued=service.issue(w,'ru1','proxy',None,0,'typed-startup')
        ident=issued['operationId'];native=relay.Native(service)
        handler=lambda store,job:relay.dispatch_relay(store,job,service=service,client_factory=native.factory,pause=lambda _:None)
        name='dispatch_relay'
    else:
        from . import test_wg_forward_delivery as forward
        service,w,_,_,policy,_=forward.setup(system)
        issued=forward.issue(service,w,policy);ident=issued['operationId'];native=forward.Native()
        handler=lambda store,job:forward.dispatch_forward(store,job,service=service,client_factory=native.factory,pause=lambda _:None)
        name='dispatch_forward'
    with system.store.engine.begin() as c:
        c.execute(update(jobs).where(jobs.c.id==ident).values(status='running',owner='startup-worker',fence=1,lease_until=time.time()+90))
    return system.store.get_job(ident),name,handler,native


@pytest.mark.parametrize('kind',['transport','relay','wg-forward'])
@pytest.mark.parametrize('change',[None,'missing-agent','revoked-agent','forged-input'])
def test_real_registry_configure_never_bootstraps_and_retains_typed_guards(postgres_system,monkeypatch,kind,change):
    system=postgres_system;job,name,handler,native=configured_job(system,kind)
    with system.store.engine.begin() as c:
        if change=='missing-agent':c.execute(delete(agents).where(agents.c.host_id=='ru1'))
        elif change=='revoked-agent':c.execute(update(agents).where(agents.c.host_id=='ru1').values(desired_status='revoked'))
        elif change=='forged-input':
            c.execute(update(jobs).where(jobs.c.id==job['id']).values(input='{"untrusted":true}'))
    job=system.store.get_job(job['id'])
    monkeypatch.setattr(registry,name,handler)
    monkeypatch.setattr(worker.state,'ensure_agent',lambda *a,**k:pytest.fail('Typed delivery must not bootstrap enrollment'))
    assert worker._execute(system.store,job,None) is True
    assert system.store.get_job(job['id'])['status']==('succeeded' if change is None else 'needs_attention')
    assert len(native.posts)==(1 if change is None else 0)
    if change=='missing-agent':
        with system.store.engine.connect() as c:
            assert c.execute(select(agents.c.id).where(agents.c.host_id=='ru1')).first() is None
