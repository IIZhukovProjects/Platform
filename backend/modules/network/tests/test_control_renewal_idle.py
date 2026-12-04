"""An idle or irrecoverably expired renewal tick cannot exclude authority reads."""
from concurrent.futures import ThreadPoolExecutor,TimeoutError
from contextlib import contextmanager
import time
import pytest
from sqlalchemy import select,update,func,create_engine
from platform_backend.modules.vps import control_delivery as module
from platform_backend.modules.vps.state_repository import agents
from .test_receipt_transactions import postgres_system
from .test_control_delivery import setup,CONTROL,confirm_control_jobs


def prepared(system,case='due'):
    service,route=setup(system);clock=[time.time()];service.clock=lambda:clock[0]
    if case!='empty':
        issued=service.issue(CONTROL,'de',route,{'ttlSeconds':90,'autoRenew':case!='off'},0,'idle-renewal')
        confirm_control_jobs(system,service,issued)
    if case in ('due','off'):clock[0]+=65
    elif case=='expired':clock[0]+=95
    return service,clock,route


@pytest.mark.parametrize('case',['empty','unexpired','off','expired'])
def test_idle_or_expired_tick_does_not_wait_for_shared_network_reader(postgres_system,case):
    service,clock,route=prepared(postgres_system,case)
    with postgres_system.store.engine.connect() as c:before=c.scalar(select(func.count()).select_from(module.deliveries))
    expected={'issued':0,'blocked':int(case=='expired')}
    with postgres_system.store.engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721430)')
        future=pool.submit(service.renew_due)
        try:assert future.result(2)==expected
        finally:reader.rollback()
        assert future.result(5)==expected
    with postgres_system.store.engine.connect() as c:assert c.scalar(select(func.count()).select_from(module.deliveries))==before


def test_due_renewal_still_needs_exclusion_and_current_paired_receipts(postgres_system):
    service,clock,route=prepared(postgres_system)
    with postgres_system.store.engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721430)');future=pool.submit(service.renew_due)
        try:
            with pytest.raises(TimeoutError):future.result(.2)
        finally:reader.rollback()
        assert future.result(5)=={'issued':1,'blocked':0}
    assert service.get(CONTROL,'de',route)['revision']==2


@pytest.mark.parametrize('change',['expired','agent'])
def test_positive_hint_is_rechecked_before_renewal_writer(postgres_system,monkeypatch,change):
    service,clock,route=prepared(postgres_system);original=module.transaction;entered=[]
    @contextmanager
    def changed(store,*args,**kw):
        if not entered:
            entered.append(True)
            if change=='expired':clock[0]+=40
            else:
                with store.engine.begin() as c:c.execute(update(agents).where(agents.c.host_id=='de').values(desired_status='revoked'))
        with original(store,*args,**kw) as c:yield c
    monkeypatch.setattr(module,'transaction',changed)
    assert service.renew_due()=={'issued':0,'blocked':1} and entered
    assert service.get(CONTROL,'de',route)['revision']==1


def test_two_replicas_only_issue_one_current_renewal(postgres_system):
    service,clock,route=prepared(postgres_system);replica=module.ControlDelivery(postgres_system.store,postgres_system.service.secrets,clock=service.clock)
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(lambda s:s.renew_due(),[service,replica]))
    assert sum(x['issued'] for x in results)==1
    assert service.get(CONTROL,'de',route)['revision']==2


def test_hint_connection_closes_before_writer_with_single_connection_pool(postgres_system):
    service,clock,route=prepared(postgres_system);original=postgres_system.store.engine
    isolated=create_engine(original.url,pool_size=1,max_overflow=0,pool_timeout=.3)
    postgres_system.store.engine=isolated
    try:assert service.renew_due()=={'issued':1,'blocked':0}
    finally:postgres_system.store.engine=original;isolated.dispose()
