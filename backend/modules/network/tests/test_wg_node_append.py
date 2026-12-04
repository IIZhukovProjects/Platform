"""Per-node WG outbox appends share frozen authority, preserving node order."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import threading
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.control_routes import transaction
from .test_receipt_transactions import postgres_system
from .test_wg_forward_delivery import setup, issue


def test_new_wg_intent_progresses_beside_unrelated_network_reader(postgres_system):
    system = postgres_system; service,w,_,_,policy,_=setup(system)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction(system.store,read_authority=True):
            value=pool.submit(issue,service,w,policy).result(3)
            assert value['current'] and value['sequence']==1


def test_independent_nodes_prepare_concurrently(postgres_system,monkeypatch):
    service,w,_,_,policy,_=setup(postgres_system)
    entered={node:threading.Event() for node in ('ru1','de')};release=threading.Event();original=service.insert
    def insert(c,scope,node,*args):
        entered[node].set();assert release.wait(8)
        return original(c,scope,node,*args)
    monkeypatch.setattr(service,'insert',insert)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first=pool.submit(issue,service,w,policy,'ru1');assert entered['ru1'].wait(3)
            second=pool.submit(issue,service,w,policy,'de')
            assert entered['de'].wait(3),'Unrelated node waited on global authority writer'
        finally:release.set()
        assert first.result(5)['nodeId']=='ru1'
        assert second.result(5)['nodeId']=='de'


def test_same_node_sequence_is_atomic(postgres_system):
    service,w,_,_,policy,_=setup(postgres_system)
    def append(key):
        try:return issue(service,w,policy,key=key)
        except DomainError as error:return error.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        values=list(pool.map(append,['one','two']))
    assert sum(isinstance(v,dict) for v in values)==1
    assert values.count('conflict')==1
    assert next(n for n in service.inventory(w)['nodes'] if n['nodeId']=='ru1')['sequence']==1


@pytest.mark.parametrize('node,blocked',[('ru1',True),('de',False)])
def test_validated_node_freezes_own_latest_intent_only(postgres_system,node,blocked):
    system=postgres_system;service,w,_,_,policy,_=setup(system);first=issue(service,w,policy)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction(system.store,read_authority=True) as c:
            row=service.row(c,first['id']);service.validate(c,row)
            future=pool.submit(issue,service,w,policy,node,1 if node=='ru1' else 0,'next')
            if blocked:
                with pytest.raises(TimeoutError):future.result(.2)
            else:assert future.result(3)['nodeId']==node
        assert future.result(5)['nodeId']==node


def test_withdrawal_retains_exclusive_network_barrier(postgres_system):
    system=postgres_system;service,w,_,_,policy,_=setup(system);issue(service,w,policy)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction(system.store,read_authority=True):
            future=pool.submit(service.withdraw,w,'ru1',1,'withdraw',2,1)
            with pytest.raises(TimeoutError):future.result(.2)
        assert future.result(5)['operation']=='withdraw'


def test_append_commits_only_outbox_queue_and_audit_under_shared_metadata(postgres_system):
    from sqlalchemy import event
    from platform_backend.infrastructure.database import authority_is_read
    system=postgres_system;service,w,_,_,policy,_=setup(system);writes=[]
    def before(c,statement,*args):
        if any(getattr(statement,key,False) for key in ('is_insert','is_update','is_delete')):
            writes.append((statement.table.name, bool(statement.is_insert), authority_is_read(c)))
    event.listen(system.store.engine,'before_execute',before)
    try:value=issue(service,w,policy)
    finally:event.remove(system.store.engine,'before_execute',before)
    assert writes and all(inserted and shared for _,inserted,shared in writes)
    assert {name for name,_,_ in writes}=={'control_jobs','internet_wg_forward_deliveries','vps_audit_events'}
    assert system.store.get_job(value['operationId']) is not None
    assert service.get(w,value['id'])['current']
