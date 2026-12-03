"""PostgreSQL report concurrency with durable sequence and authority fencing."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import threading
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.network.egress_repository import Records
from .test_receipt_transactions import postgres_system
from .test_egress_discovery import ADMIN


def test_report_commits_while_unrelated_authority_reader_is_active(postgres_system):
    s=postgres_system
    with ThreadPoolExecutor(max_workers=1) as pool, s.store.engine.connect() as reader:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721430)')
        try:
            result=pool.submit(s.service.report,s.observations(2),actor=ADMIN).result(5)
            assert result=={'revision':1,'accepted':4}
        finally:reader.rollback()
    with s.store.engine.connect() as c:
        assert {n['sequence'] for n in Records(c).nodes()}=={2}


def test_same_report_floor_has_one_winner(postgres_system):
    s=postgres_system
    def send():
        try:return s.service.report(s.observations(2),actor=ADMIN)
        except DomainError as error:return error.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:send(),range(2)))
    assert results.count('conflict')==1
    assert sum(isinstance(v,dict) and v['accepted']==4 for v in results)==1


def test_report_freezes_configuration_until_evidence_commits(postgres_system,monkeypatch):
    s=postgres_system;entered=threading.Event();release=threading.Event()
    original=Records.save_node
    def held(records,node):
        if node['sequence']==2 and not entered.is_set():
            entered.set();assert release.wait(10)
        return original(records,node)
    monkeypatch.setattr(Records,'save_node',held)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            report=pool.submit(s.service.report,s.observations(2),actor=ADMIN)
            assert entered.wait(5)
            revoke=pool.submit(s.service.configure,ADMIN,s.config,1,'observation-revision-change')
            with pytest.raises(TimeoutError):revoke.result(.2)
            release.set();assert report.result(5)['accepted']==4;revoke.result(5)
        finally:release.set()
    with pytest.raises(DomainError) as error:s.service.report(s.observations(3),actor=ADMIN)
    assert error.value.code=='conflict'


def test_report_write_failure_rolls_back_all_nodes(postgres_system,monkeypatch):
    s=postgres_system;original=Records.save_node;count=0
    def fail(records,node):
        nonlocal count
        count+=1
        if count==2:raise RuntimeError('Owned report fault')
        return original(records,node)
    monkeypatch.setattr(Records,'save_node',fail)
    with pytest.raises(RuntimeError):s.service.report(s.observations(2),actor=ADMIN)
    with s.store.engine.connect() as c:
        assert {n['sequence'] for n in Records(c).nodes()}=={1}


@pytest.mark.parametrize('mutation',['workload','host'])
def test_report_freezes_current_controller_then_rejects_revocation(postgres_system,monkeypatch,mutation):
    s=postgres_system;workload,_=s.identity('ru1','svc-vpn')
    entered=threading.Event();release=threading.Event();original=Records.save_node
    def held(records,node):
        if node['sequence']==2 and not entered.is_set():
            entered.set();assert release.wait(10)
        return original(records,node)
    monkeypatch.setattr(Records,'save_node',held)
    def revoke():
        if mutation=='workload':s.workloads.repository.revoke(workload['id'])
        else:s.store.save_host('ru1',status='detached')
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            report=pool.submit(s.service.report,s.observations(2),workload=workload)
            assert entered.wait(5)
            revocation=pool.submit(revoke)
            with pytest.raises(TimeoutError):revocation.result(.2)
            release.set();assert report.result(5)['accepted']==4;revocation.result(5)
        finally:release.set()
    with pytest.raises(DomainError) as error:s.service.report(s.observations(3),workload=workload)
    assert error.value.code=='forbidden'
