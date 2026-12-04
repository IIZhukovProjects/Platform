"""Only proven distinct relay components can overlap at control-queue admission."""
import json
import pytest
from sqlalchemy import select, update
from platform_backend.modules.vps.repository import jobs
from platform_backend.modules.network.egress_repository import Records
from platform_backend.modules.network.relay_delivery import intents, probes
from .test_receipt_transactions import postgres_system
from .test_relay_delivery import setup, Native, run
from .test_transport_delivery import CONTROL, Native as DataNative, apply_all


def prepared(system):
    relay,a,w=setup(system)
    with system.store.engine.connect() as c:
        b=next(x for x in Records(c).allocations() if x['gatewayVpsId']=='ru2' and x['exitVpsId']=='de')
    data=relay.transport
    value=data.issue(CONTROL,b['id'],b['incarnation'],0,'second-carrier')
    apply_all(system,data,value,DataNative(data))
    first=relay.issue(w,'de','exit',a['id'],0,'first-exit')
    second=relay.issue(w,'de','exit',b['id'],0,'second-exit')
    native=Native(relay)
    run(system,relay,first,native);run(system,relay,second,native)
    # Setup dispatches use the real typed dispatcher and ACKs; mark only this
    # disposable fixture's setup queue records terminal before admission tests.
    with system.store.engine.begin() as c:
        c.execute(update(jobs).values(status='succeeded'))
    return relay,w,a,b,first,second


def test_other_component_probe_progresses_behind_writer_with_real_authorization(postgres_system):
    system=postgres_system;relay,w,a,b,first,second=prepared(system)
    newer=relay.issue(w,'de','exit',a['id'],1,'renew-first')
    probe=relay.probe(w,second['id'],'probe-second')
    writer=system.store.claim('writer',lane='control');assert writer['id']==newer['operationId']
    reader=system.store.claim('reader',lane='control')
    assert reader and reader['id']==probe['probe']['operationId']
    authorized=relay.authorize_job(reader)
    assert authorized.operation=='inspect' and authorized.authority['componentId']==second['componentId']
    result=run(system,relay,probe,Native(relay),probe=True)
    assert result['receipt']['status']=='http-ready'


def test_other_component_writer_progresses_beside_active_inspection(postgres_system):
    system=postgres_system;relay,w,a,b,first,second=prepared(system)
    probe=relay.probe(w,second['id'],'inspect-second')
    newer=relay.issue(w,'de','exit',a['id'],1,'renew-first')
    reader=system.store.claim('reader',lane='control');assert reader['id']==probe['probe']['operationId']
    writer=system.store.claim('writer',lane='control')
    assert writer and writer['id']==newer['operationId']
    assert relay.authorize_job(reader).operation=='inspect'


def test_same_component_still_excludes_writer(postgres_system):
    system=postgres_system;relay,w,a,b,first,second=prepared(system)
    probe=relay.probe(w,first['id'],'inspect-first')
    newer=relay.issue(w,'de','exit',a['id'],1,'renew-first')
    assert system.store.claim('reader',lane='control')['id']==probe['probe']['operationId']
    assert system.store.claim('writer',lane='control') is None


@pytest.mark.parametrize('fault',['generation','revision','controller','reference','writer-job','withdraw'])
def test_unproven_or_global_floor_change_never_gets_component_overlap(postgres_system,fault):
    system=postgres_system;relay,w,a,b,first,second=prepared(system)
    newer=relay.issue(w,'de','exit',a['id'],1,'renew-first')
    probe=relay.probe(w,second['id'],'probe-second')
    with system.store.engine.begin() as c:
        row=dict(c.execute(select(intents).where(intents.c.id==newer['id'])).mappings().one())
        if fault=='generation':c.execute(update(intents).where(intents.c.id==newer['id']).values(generation=row['generation']+1))
        elif fault=='revision':
            plan=json.loads(row['plan']);plan['grant']['revision']+=1
            c.execute(update(intents).where(intents.c.id==newer['id']).values(plan=json.dumps(plan)))
        elif fault=='controller':c.execute(update(intents).where(intents.c.id==newer['id']).values(controller='{}'))
        elif fault=='writer-job':c.execute(update(intents).where(intents.c.id==newer['id']).values(job_id='wrong-job'))
        elif fault=='withdraw':c.execute(update(intents).where(intents.c.id==newer['id']).values(operation='withdraw'))
        else:c.execute(update(probes).where(probes.c.job_id==probe['probe']['operationId']).values(delivery_id=first['id']))
    assert system.store.claim('writer',lane='control')['id']==newer['operationId']
    assert system.store.claim('reader',lane='control') is None
