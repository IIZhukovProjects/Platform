"""Private key authorization must coexist with native observation foreign keys."""
import threading
from concurrent.futures import ThreadPoolExecutor
import pytest
from sqlalchemy import event
from platform_backend.modules.vps.repository import get_agent
from platform_backend.modules.vps.state_repository import observe_agent
from .test_receipt_transactions import postgres_system
from .test_transport_delivery import setup as transport_setup, CONTROL
from .test_relay_delivery import setup as relay_setup


@pytest.mark.parametrize('plane',['transport','relay'])
def test_private_authorization_does_not_deadlock_native_receipt_foreign_key(postgres_system,plane):
    s=postgres_system
    if plane=='transport':
        broker,a=transport_setup(s);value=broker.issue(CONTROL,a['id'],1,0,'private-observer-lock-order')
    else:
        broker,a,w=relay_setup(s);value=broker.issue(w,'ru1','proxy',None,0,'private-observer-lock-order')
    job=s.store.get_job(next(o['operationId'] for o in value['operations'] if o['nodeId']=='ru1')) if plane=='transport' else s.store.get_job(value['operationId'])
    agent=get_agent(s.store,'ru1');receipt={'agent':{'identity':agent['remote_identity'],'version':agent['observed_version'],'configGeneration':agent['applied_generation'],'credentialGeneration':agent['credential_generation']},'testMarker':'private-authority-fk'}
    reader_at_agent=threading.Event();release=threading.Event();writer_at_fk=threading.Event()
    def pause(c,cursor,statement,parameters,context,many):
        name=threading.current_thread().name
        if name.startswith('private-authority') and not reader_at_agent.is_set() and 'FROM vps_agents' in statement and 'FOR UPDATE' in statement:
            reader_at_agent.set();assert release.wait(8)
        if name.startswith('native-agent-receipt') and statement.startswith('INSERT INTO vps_observations'):
            writer_at_fk.set()
    event.listen(s.store.engine,'before_cursor_execute',pause)
    try:
        with ThreadPoolExecutor(max_workers=1,thread_name_prefix='private-authority') as readers,ThreadPoolExecutor(max_workers=1,thread_name_prefix='native-agent-receipt') as writers:
            authorization=readers.submit(broker.authorize_job,job,read_keys=True)
            try:
                assert reader_at_agent.wait(5)
                writing=writers.submit(observe_agent,s.store,'ru1',receipt)
                assert writer_at_fk.wait(5)
            finally:release.set()
            assert authorization.result(6).command is not None
            writing.result(6)
    finally:
        release.set();event.remove(s.store.engine,'before_cursor_execute',pause)


@pytest.mark.parametrize('plane',['transport','relay'])
@pytest.mark.parametrize('mutation',['status','credential'])
def test_private_authorization_still_freezes_host_metadata(postgres_system,monkeypatch,plane,mutation):
    from concurrent.futures import TimeoutError
    s=postgres_system
    if plane=='transport':
        broker,a=transport_setup(s);value=broker.issue(CONTROL,a['id'],1,0,'private-host-freeze')
        job=s.store.get_job(next(o['operationId'] for o in value['operations'] if o['nodeId']=='ru1'))
    else:
        broker,a,w=relay_setup(s);value=broker.issue(w,'ru1','proxy',None,0,'private-host-freeze');job=s.store.get_job(value['operationId'])
    original=broker.authorize;entered=threading.Event();release=threading.Event()
    def held(*args,**kwargs):
        result=original(*args,**kwargs)
        # Relay configuration now has a public preflight before its private
        # transaction. Exercise the private freeze, not the gap between phases.
        if kwargs.get('read_keys'):
            entered.set();assert release.wait(8)
        return result
    monkeypatch.setattr(broker,'authorize',held)
    host=s.store.host('ru1');credentials=s.store.decrypt(host['credential']);credentials['password']='owned-test-rotation'
    change={'status':'detached'} if mutation=='status' else {'credential':s.store.encrypt(credentials)}
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            authorization=pool.submit(broker.authorize_job,job,read_keys=True);assert entered.wait(5)
            update=pool.submit(s.store.save_host,'ru1',**change)
            with pytest.raises(TimeoutError):update.result(.2)
            release.set();assert authorization.result(5).command is not None;update.result(5)
        finally:release.set()
    assert s.store.host('ru1')[next(iter(change))]==next(iter(change.values()))
