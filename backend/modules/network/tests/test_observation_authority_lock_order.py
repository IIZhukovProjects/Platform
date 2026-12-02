"""A real observation writer must not deadlock complete VPN authority readers."""
import importlib,json,os,threading,time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
import pytest
from sqlalchemy import create_engine,event,text
from platform_backend.modules.vps.repository import Store,get_agent
from platform_backend.modules.vps.queries import write_snapshot
from platform_backend.modules.network.tests.test_transport_delivery import setup as transport_setup,CONTROL
from platform_backend.modules.network.tests.test_relay_delivery import setup as relay_setup


@pytest.mark.skipif(not os.environ.get('PLATFORM_TEST_POSTGRES_URL'),reason='Set PLATFORM_TEST_POSTGRES_URL')
@pytest.mark.parametrize('kind',['transport','relay'])
def test_observation_writer_cannot_invert_host_agent_locks_of_live_authority(tmp_path,monkeypatch,kind):
    module=importlib.import_module('platform_backend.modules.network.tests.test_egress_discovery')
    admin=create_engine(os.environ['PLATFORM_TEST_POSTGRES_URL']);schema='observation_authority_'+uuid4().hex
    with admin.begin() as c:c.exec_driver_sql('CREATE SCHEMA '+schema)
    url=admin.url.update_query_dict({'options':'-csearch_path='+schema})
    monkeypatch.setattr(module,'Store',lambda _url,key,state_dir:Store(url,key,state_dir))
    fixture=module.system.__wrapped__(tmp_path);reader_has_host=threading.Event();release_reader=threading.Event();writer_started=threading.Event();writer_pid=[];engine=None
    def pause_reader(c,cursor,statement,parameters,context,executemany):
        if (threading.current_thread().name.startswith('vpn-authority-reader')
                and not reader_has_host.is_set() and 'FROM vps_agents' in statement and 'FOR SHARE' in statement):
            reader_has_host.set();assert release_reader.wait(8),'Test did not release reader'
    try:
        system=next(fixture);engine=system.store.engine
        if kind=='transport':
            broker,a=transport_setup(system);issued=broker.issue(CONTROL,a['id'],1,0,'observation-read-order')
            job=system.store.get_job(next(o['operationId'] for o in issued['operations'] if o['nodeId']=='ru1'))
            read=lambda:broker.authorize_job(job,read_keys=False)
        else:
            broker,a,w=relay_setup(system);issued=broker.issue(w,'ru1','proxy',None,0,'observation-read-order')
            read=lambda:broker.get(w,issued['id'])
        host=system.store.host('ru1');agent=get_agent(system.store,'ru1')
        result={'agent':{'identity':agent['remote_identity'],'version':agent['observed_version'],
            'configGeneration':agent['applied_generation'],'credentialGeneration':agent['credential_generation']},
            'testMarker':'host-before-agent'}
        def write():
            with engine.begin() as c:
                writer_pid.append(c.exec_driver_sql('SELECT pg_backend_pid()').scalar_one());writer_started.set()
                write_snapshot(system.store,c,host,result)
        event.listen(engine,'before_cursor_execute',pause_reader)
        with ThreadPoolExecutor(max_workers=1,thread_name_prefix='vpn-authority-reader') as readers,ThreadPoolExecutor(max_workers=1,thread_name_prefix='vps-observation-writer') as writers:
            reading=readers.submit(read)
            try:
                assert reader_has_host.wait(5),'Full authority did not reach its agent lock'
                writing=writers.submit(write);assert writer_started.wait(3)
                deadline=time.monotonic()+3;blocked=False
                while time.monotonic()<deadline:
                    with admin.connect() as c:blocked=c.scalar(text('SELECT cardinality(pg_blocking_pids(:pid))>0'),{'pid':writer_pid[0]})
                    if blocked:break
                    time.sleep(.01)
                assert blocked,'Writer did not contend with the actual authority reader'
            finally:release_reader.set()
            # Old agent→host order deadlocks here: the reader holds the host,
            # writer holds the agent, and each next operation needs the other.
            assert reading.result(timeout=6) is not None
            writing.result(timeout=6)
        assert json.loads(system.store.host('ru1')['observation'])['testMarker']=='host-before-agent'
        assert read() is not None # The observation did not revoke/relax authority.
    finally:
        release_reader.set()
        try:
            if engine is not None and event.contains(engine,'before_cursor_execute',pause_reader):
                event.remove(engine,'before_cursor_execute',pause_reader)
            fixture.close()
        finally:
            with admin.begin() as c:c.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
            admin.dispose()


@pytest.mark.skipif(not os.environ.get('PLATFORM_TEST_POSTGRES_URL'),reason='Set PLATFORM_TEST_POSTGRES_URL')
def test_observation_host_lock_allows_concurrent_agent_receipt_foreign_key(tmp_path,monkeypatch):
    from platform_backend.modules.vps.state_repository import observe_agent,observations
    from sqlalchemy import select
    module=importlib.import_module('platform_backend.modules.network.tests.test_egress_discovery')
    admin=create_engine(os.environ['PLATFORM_TEST_POSTGRES_URL']);schema='observation_fk_'+uuid4().hex
    with admin.begin() as c:c.exec_driver_sql('CREATE SCHEMA '+schema)
    url=admin.url.update_query_dict({'options':'-csearch_path='+schema})
    monkeypatch.setattr(module,'Store',lambda _url,key,state_dir:Store(url,key,state_dir))
    fixture=module.system.__wrapped__(tmp_path);agent_held=threading.Event();release_agent=threading.Event();snapshot_started=threading.Event();snapshot_pid=[];engine=None
    def pause_receipt(c,cursor,statement,parameters,context,executemany):
        if (threading.current_thread().name.startswith('direct-agent-receipt')
                and not agent_held.is_set() and statement.startswith('INSERT INTO vps_observations')):
            agent_held.set();assert release_agent.wait(8),'Test did not release agent receipt'
    try:
        system=next(fixture);transport_setup(system);engine=system.store.engine
        host=system.store.host('ru1');agent=get_agent(system.store,'ru1')
        identity={'agent':{'identity':agent['remote_identity'],'version':agent['observed_version'],
            'configGeneration':agent['applied_generation'],'credentialGeneration':agent['credential_generation']}}
        def snapshot():
            with engine.begin() as c:
                snapshot_pid.append(c.exec_driver_sql('SELECT pg_backend_pid()').scalar_one());snapshot_started.set()
                write_snapshot(system.store,c,host,{**identity,'testMarker':'snapshot'})
        event.listen(engine,'before_cursor_execute',pause_receipt)
        with ThreadPoolExecutor(max_workers=1,thread_name_prefix='direct-agent-receipt') as receipts,ThreadPoolExecutor(max_workers=1,thread_name_prefix='snapshot-writer') as snapshots:
            receipt=receipts.submit(observe_agent,system.store,'ru1',{**identity,'testMarker':'native-receipt'})
            try:
                assert agent_held.wait(5),'Actual agent receipt did not hold its agent row'
                saving=snapshots.submit(snapshot);assert snapshot_started.wait(3)
                deadline=time.monotonic()+3;blocked=False
                while time.monotonic()<deadline:
                    with admin.connect() as c:blocked=c.scalar(text('SELECT cardinality(pg_blocking_pids(:pid))>0'),{'pid':snapshot_pid[0]})
                    if blocked:break
                    time.sleep(.01)
                assert blocked,'Snapshot did not contend with the actual receipt writer'
            finally:release_agent.set()
            receipt.result(timeout=6);saving.result(timeout=6)
        with engine.connect() as c:
            markers={json.loads(payload).get('testMarker') for payload in c.scalars(select(observations.c.payload).where(observations.c.host_id=='ru1'))}
        assert {'native-receipt','snapshot'}<=markers
        assert json.loads(system.store.host('ru1')['observation'])['testMarker']=='snapshot'
    finally:
        release_agent.set()
        try:
            if engine is not None and event.contains(engine,'before_cursor_execute',pause_receipt):event.remove(engine,'before_cursor_execute',pause_receipt)
            fixture.close()
        finally:
            with admin.begin() as c:c.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
            admin.dispose()
