"""Complete typed guards may share metadata reads; secret delivery stays exclusive."""
import pytest
from sqlalchemy import event
from sqlalchemy.sql import visitors
from platform_backend.modules.secrets.repository import audit as secret_audit
from platform_backend.infrastructure.database import authority_is_read
from .test_egress_discovery import system
from .test_transport_delivery import setup as transport_setup,CONTROL
from .test_relay_delivery import setup as relay_setup


@pytest.mark.parametrize('kind',['transport','relay'])
@pytest.mark.parametrize('read_keys',[False,True])
def test_full_authorization_uses_shared_rows_only_for_non_mutating_read(system,kind,read_keys):
    if kind=='transport':
        service,a=transport_setup(system)
        value=service.issue(CONTROL,a['id'],1,0,'shared-guard')
        job=system.store.get_job(value['operations'][0]['operationId'])
    else:
        service,a,w=relay_setup(system)
        value=service.issue(w,'ru1','proxy',None,0,'shared-guard')
        job=system.store.get_job(value['operationId'])
    locks=[];reads=[];writes=[];private_reads=[]
    def before(connection,statement,multiparams,params,execution_options):
        lock=getattr(statement,'_for_update_arg',None)
        if lock is not None:
            locks.append((authority_is_read(connection),lock.read))
        private=any(getattr(node,'name',None)=='managed_secret_versions' for node in visitors.iterate(statement))
        if private:
            private_reads.append(statement)
            assert not authority_is_read(connection), 'Private TLS delivery crossed into public metadata scope'
        if authority_is_read(connection):
            reads.append(statement)
            assert not (getattr(statement,'is_insert',False) or getattr(statement,'is_update',False) or getattr(statement,'is_delete',False))
        elif getattr(statement,'is_insert',False):writes.append(statement)
    event.listen(system.store.engine,'before_execute',before)
    try:authorized=service.authorize_job(job,read_keys=read_keys)
    finally:event.remove(system.store.engine,'before_execute',before)
    assert authorized.operation=='configure' and len(locks)>=4
    assert all(mode==shared for mode,shared in locks)
    if read_keys:
        assert writes and private_reads # Audited private delivery remains exclusive.
        if kind=='relay':assert reads # Fully validated public preflight precedes the private recheck.
        else:assert not reads
        modes=[shared for _,shared in locks]
        assert False in modes and not any(modes[modes.index(False):])
    else:
        assert reads and not writes and authorized.command is None
        assert all(shared for _,shared in locks)


def reader(system,kind):
    if kind=='http-route-inventory':
        from platform_backend.modules.network.route_inventory import ControllerRoutes
        workload,_=system.identity('ru1','svc-vpn')
        call=lambda:ControllerRoutes(system.service).inventory(workload)
    elif kind in ('controller-configuration','application-configuration'):
        workload,_=system.identity('ru1','svc-vpn')
        call=(lambda:system.service.controller_configuration(workload)) if kind.startswith('controller-') else (lambda:system.service.application_configuration(workload))
    elif kind.startswith('node-'):
        from .test_node_operations import queued
        _,workload,job=queued(system)
        if kind.endswith('authorize'):call=lambda:system.service.authorize_node_job(job)
        elif kind.endswith('status'):call=lambda:system.service.node_operation(workload,job['id'])
        else:
            system.service.node_dispatch(job)
            call=lambda:system.service.node_dispatch(job)
    elif kind.startswith('session-'):
        from .test_wg_sessions import queued
        _,workload,broker,job=queued(system)
        if kind.endswith('authorize'):call=lambda:broker.authorize_job(job)
        elif kind.endswith('status'):call=lambda:broker.operation(workload,job['id'])
        else:
            broker.dispatch(job)
            call=lambda:broker.dispatch(job)
    elif kind.startswith('transport-'):
        from platform_backend.modules.network.transport_controller import ControllerTransports
        _,allocation=transport_setup(system)
        workload,_=system.identity('ru1','svc-vpn')
        broker=ControllerTransports(system.service)
        issued=broker.issue(workload,allocation['id'],1,0,'reader',1,1)
        call=(lambda:broker.inventory(workload)) if kind.endswith('inventory') else (lambda:broker.status(workload,issued['id']))
    elif kind.startswith('relay-'):
        broker,_,workload=relay_setup(system)
        issued=broker.issue(workload,'ru1','proxy',None,0,'reader')
        call=(lambda:broker.inventory(workload)) if kind.endswith('inventory') else (lambda:broker.get(workload,issued['id']))
    else:
        from .test_wg_forward_delivery import setup,issue
        broker,workload,_,_,policy,_=setup(system)
        issued=issue(broker,workload,policy)
        if kind.endswith('inventory'):call=lambda:broker.inventory(workload)
        elif kind.endswith('status'):call=lambda:broker.get(workload,issued['id'])
        else:call=lambda:broker.authorize_job(system.store.get_job(issued['operationId']))
    return workload,call


READERS=['transport-inventory','transport-status','relay-inventory','relay-status',
         'forward-inventory','forward-status','forward-authorize',
         'node-authorize','node-status','node-dispatch-cache',
         'session-authorize','session-status','session-dispatch-cache',
         'controller-configuration','application-configuration','http-route-inventory']


@pytest.mark.parametrize('kind',READERS)
def test_controller_readers_share_rows_and_do_not_mutate(system,kind):
    _,call=reader(system,kind);locks=[];queries=[];audits=[]
    def before(connection,statement,*args):
        # Loading the durable job reference is separate from authorization.
        if not authority_is_read(connection):return
        queries.append(statement)
        if kind=='controller-configuration' and getattr(statement,'is_insert',False) and getattr(statement,'table',None) is secret_audit:
            audits.append(statement) # Normal signing-key reveal appends its mandatory audit in the shared read.
            return
        assert not any(getattr(statement,flag,False) for flag in ('is_insert','is_update','is_delete'))
        lock=getattr(statement,'_for_update_arg',None)
        if lock is not None:locks.append(lock.read)
    event.listen(system.store.engine,'before_execute',before)
    try:call()
    finally:event.remove(system.store.engine,'before_execute',before)
    assert queries and all(locks)
    if kind=='controller-configuration':assert audits
    else:assert not audits
    if kind.startswith(('transport-','relay-','forward-')):assert locks


@pytest.mark.parametrize('kind',READERS)
def test_postgres_controller_readers_overlap_and_still_observe_revocation(tmp_path,monkeypatch,kind):
    import importlib,os
    from concurrent.futures import ThreadPoolExecutor,TimeoutError
    from uuid import uuid4
    from sqlalchemy import create_engine
    from platform_backend.common.errors import DomainError
    from platform_backend.modules.vps.repository import Store
    from platform_backend.modules.vps.control_routes import transaction
    url=os.environ.get('PLATFORM_TEST_POSTGRES_URL')
    if not url:pytest.skip('Set PLATFORM_TEST_POSTGRES_URL for real PostgreSQL locking')
    admin=create_engine(url);schema='authority_readers_'+uuid4().hex
    with admin.begin() as c:c.exec_driver_sql('CREATE SCHEMA '+schema)
    target=admin.url.update_query_dict({'options':'-csearch_path='+schema})
    module=importlib.import_module('platform_backend.modules.network.tests.test_egress_discovery')
    monkeypatch.setattr(module,'Store',lambda _url,key,state_dir:Store(target,key,state_dir))
    generator=module.system.__wrapped__(tmp_path)
    try:
        system=next(generator);workload,call=reader(system,kind)
        def writer():
            with transaction(system.store):return True
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction(system.store,read_authority=True):
                assert pool.submit(call).result(timeout=3) is not None
                pending=pool.submit(writer)
                with pytest.raises(TimeoutError):pending.result(timeout=.2)
            assert pending.result(timeout=3)
        system.workloads.repository.revoke(workload['id'])
        with pytest.raises(DomainError):call()
    finally:
        generator.close()
        with admin.begin() as c:c.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()
