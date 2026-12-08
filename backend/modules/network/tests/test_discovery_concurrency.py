"""Concurrent discovery keeps sticky session writes without global authority EX."""
from concurrent.futures import ThreadPoolExecutor,TimeoutError
import hashlib,threading
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.control_routes import transaction
from platform_backend.modules.network.egress_repository import Records
from .test_receipt_transactions import postgres_system
from .test_egress_discovery import resolve,ADMIN


def test_discovery_overlaps_an_independent_authority_reader(postgres_system):
    system=postgres_system
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction(system.store,read_authority=True):
            value=pool.submit(resolve,system,affinityKey='reader-overlap').result(3)
            assert value['exitId']=='de'


def test_independent_affinities_can_save_sessions_concurrently(postgres_system,monkeypatch):
    system=postgres_system;entered={key:threading.Event() for key in ('one','two')};release=threading.Event()
    hashes={hashlib.sha256(key.encode()).hexdigest():key for key in entered};original=Records.save_session
    def save(records,value,new=False):
        key=hashes.get(value['affinity'])
        if key:
            entered[key].set();assert release.wait(10),'Discovery test barrier was not released'
        return original(records,value,new)
    monkeypatch.setattr(Records,'save_session',save)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first=pool.submit(resolve,system,affinityKey='one');assert entered['one'].wait(3)
            second=pool.submit(resolve,system,affinityKey='two')
            assert entered['two'].wait(3),'Unrelated affinity blocked on global network authority'
        finally:release.set()
        assert first.result(5)['routeSessionId']!=second.result(5)['routeSessionId']


def test_same_affinity_creates_one_persistent_sticky_session(postgres_system):
    system=postgres_system
    with ThreadPoolExecutor(max_workers=4) as pool:
        values=list(pool.map(lambda _:resolve(system,affinityKey='shared-affinity'),range(4)))
    assert len({v['routeSessionId'] for v in values})==1
    assert len({v['exitId'] for v in values})==1
    with system.service.repository.transaction(read_authority=True) as records:
        assert records.session(values[0]['routeSessionId'])['exit_id']==values[0]['exitId']


def test_negative_publication_waits_for_final_signing_guard(postgres_system,monkeypatch):
    import platform_backend.modules.network.egress_service as module
    system=postgres_system;entered=threading.Event();release=threading.Event();original=module.jwt.encode
    def sign(*args,**kwargs):
        entered.set();assert release.wait(10),'Signing test barrier was not released'
        return original(*args,**kwargs)
    monkeypatch.setattr(module.jwt,'encode',sign)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            request=pool.submit(resolve,system);assert entered.wait(3)
            rows=system.observations(2)
            for row in rows:
                if row['vpsId'] in ('ru1','ru2'):row.update(ready=False,state='down')
            negative=pool.submit(system.service.report,rows,actor=ADMIN)
            with pytest.raises(TimeoutError):negative.result(.2)
        finally:release.set()
        assert request.result(5)['credential'];negative.result(5)
    with pytest.raises(DomainError) as error:resolve(system)
    assert error.value.code=='unavailable'


def test_shared_authority_commits_only_session_writes_and_keeps_secret_audit_separate(postgres_system):
    from sqlalchemy import event
    from platform_backend.infrastructure.database import authority_is_read
    system=postgres_system;shared_writes=[];private_writes=[];roots={}
    def before(c,statement,*args):
        if any(getattr(statement,k,False) for k in ('is_insert','is_update','is_delete')):
            (shared_writes if authority_is_read(c) else private_writes).append(statement.table.name)
            roots.setdefault(c.get_transaction(),set()).add(statement.table.name)
    event.listen(system.store.engine,'before_execute',before)
    try:value=resolve(system,affinityKey='write-scope')
    finally:event.remove(system.store.engine,'before_execute',before)
    assert set(shared_writes)=={'internet_route_sessions','managed_secret_audit'}
    assert not private_writes
    # Both scopes share metadata locks, but the private audit still commits in
    # its own transaction before the final route session is updated.
    assert all(tables in ({'internet_route_sessions'},{'managed_secret_audit'}) for tables in roots.values())
    assert len(roots)>=2
    with system.service.repository.transaction(read_authority=True) as records:
        assert records.session(value['routeSessionId']) is not None


def test_explicit_session_updates_lock_saved_affinity_not_new_hint(postgres_system,monkeypatch):
    system=postgres_system;value=resolve(system,affinityKey='original');entered=threading.Event();second=threading.Event();release=threading.Event();counter=0;mutex=threading.Lock();original=Records.save_session
    def save(records,row,new=False):
        nonlocal counter
        with mutex:counter+=1;index=counter
        if index==1:
            entered.set();assert release.wait(10),'Session test barrier was not released'
        else:second.set()
        return original(records,row,new)
    monkeypatch.setattr(Records,'save_session',save)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first=pool.submit(resolve,system,affinityKey='original');assert entered.wait(3)
            update=pool.submit(resolve,system,affinityKey='different-hint',routeSessionId=value['routeSessionId'])
            assert not second.wait(.2),'Explicit session ignored its original affinity lock'
        finally:release.set()
        assert first.result(5)['routeSessionId']==update.result(5)['routeSessionId']==value['routeSessionId']


def test_waiting_for_hot_affinity_does_not_block_negative_observations(postgres_system):
    import json
    from sqlalchemy import event
    system=postgres_system;waiting=threading.Event()
    subject='service:'+hashlib.sha256(json.dumps(['project','app','prod','svc-ai']).encode()).hexdigest()
    affinity=hashlib.sha256(b'hot-affinity').hexdigest()
    def before(c,cursor,statement,parameters,*args):
        if 'pg_advisory_xact_lock(' in statement and isinstance(parameters,dict) and parameters.get('key',0)>=1<<62:waiting.set()
    with ThreadPoolExecutor(max_workers=2) as pool,system.store.engine.connect() as holder:
        Records(holder).lock_route_session(subject,'binding-ai',affinity)
        event.listen(system.store.engine,'before_cursor_execute',before)
        try:
            request=pool.submit(resolve,system,affinityKey='hot-affinity');assert waiting.wait(3)
            rows=system.observations(2)
            for row in rows:
                if row['vpsId'] in ('ru1','ru2'):row.update(ready=False,state='down')
            publication=pool.submit(system.service.report,rows,actor=ADMIN)
            assert publication.result(3)['accepted']==len(rows)
        finally:
            holder.rollback();event.remove(system.store.engine,'before_cursor_execute',before)
        with pytest.raises(DomainError):request.result(5)


def test_session_change_between_key_read_and_signing_is_not_returned(postgres_system,monkeypatch):
    from sqlalchemy import select
    from platform_backend.modules.network.egress_repository import sessions
    import platform_backend.modules.network.egress_service as module
    system=postgres_system;first=resolve(system);original=system.service.proxy_signing_key;signed=[]
    # Inject after the atomic key-read commit, before final route validation.
    def reveal(*args,**kwargs):
        value=original(*args,**kwargs)
        with system.service.repository.transaction() as records:
            row=dict(records.connection.execute(select(sessions)).mappings().one());row['exit_id']='nl';records.save_session(row)
        return value
    monkeypatch.setattr(system.service,'proxy_signing_key',reveal)
    monkeypatch.setattr(module.jwt,'encode',lambda *a,**k:signed.append(True))
    with pytest.raises(DomainError,match='Route session changed during discovery'):resolve(system,routeSessionId=first['routeSessionId'])
    assert not signed


def test_client_catalog_removal_during_key_read_cannot_issue_token(postgres_system,monkeypatch):
    import platform_backend.modules.network.egress_service as module
    system=postgres_system;removed=[];signed=[];original_one=system.service.catalog.one;original_reveal=system.service.proxy_signing_key
    def one(kind,ident,**kwargs):
        if removed and kind=='services' and ident=='svc-ai':raise DomainError('not_found','Catalog object not found')
        return original_one(kind,ident,**kwargs)
    # Inject after the atomic key-read commit, before final route validation.
    def reveal(*args,**kwargs):
        value=original_reveal(*args,**kwargs);removed.append(True);return value
    monkeypatch.setattr(system.service.catalog,'one',one);monkeypatch.setattr(system.service,'proxy_signing_key',reveal)
    monkeypatch.setattr(module.jwt,'encode',lambda *a,**k:signed.append(True))
    with pytest.raises(DomainError):resolve(system)
    assert removed and not signed


def test_optimistic_scope_is_rechecked_after_configuration_change(postgres_system,monkeypatch):
    from copy import deepcopy
    system=postgres_system;original=system.service._discovery_session_scope
    def scope(workload,request):
        value=original(workload,request)
        changed=deepcopy(system.config);changed['bindings'][0]['id']='binding-replaced'
        system.service.configure(ADMIN,changed,1,'replace-during-preflight')
        monkeypatch.setattr(system.service.secrets,'reveal',lambda *a,**k:pytest.fail('Changed scope revealed a key'))
        return value
    monkeypatch.setattr(system.service,'_discovery_session_scope',scope)
    with pytest.raises(DomainError,match='Internet session scope changed during discovery'):resolve(system)
