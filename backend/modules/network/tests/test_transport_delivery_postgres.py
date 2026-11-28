"""Optional isolated PostgreSQL check for paired sequence CAS, ACK and secret guards."""
import importlib
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
import pytest
from sqlalchemy import create_engine,select,func
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.repository import Store
from platform_backend.modules.network.transport_delivery import batches
from platform_backend.modules.network.tests.test_transport_delivery import setup,Native,CONTROL,apply_all
from platform_backend.modules.secrets.models import Availability
from platform_backend.modules.network.transport_credentials import link_credentials


@pytest.mark.skipif(not os.environ.get('PLATFORM_TEST_POSTGRES_URL'),reason='Set PLATFORM_TEST_POSTGRES_URL')
def test_postgres_pair_sequence_ack_and_internal_secret_guards(tmp_path,monkeypatch):
    module=importlib.import_module('platform_backend.modules.network.tests.test_egress_discovery')
    admin=create_engine(os.environ['PLATFORM_TEST_POSTGRES_URL'])
    schema='transport_test_'+uuid4().hex
    with admin.begin() as connection:connection.exec_driver_sql('CREATE SCHEMA '+schema)
    url=admin.url.update_query_dict({'options':'-csearch_path='+schema})
    monkeypatch.setattr(module,'Store',lambda _url,key,state_dir:Store(url,key,state_dir))
    generator=module.system.__wrapped__(tmp_path)
    try:
        system=next(generator);service,a=setup(system)
        def issue(key):
            try:return service.issue(CONTROL,a['id'],1,0,key)
            except DomainError as error:
                assert error.code=='revision_mismatch';return None
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(issue,['one','two']))
        successful=[r for r in results if r];assert len(successful)==1
        issued=successful[0];native=Native(service);apply_all(system,service,issued,native)
        round=service.probe(CONTROL,issued['id'],'round');apply_all(system,service,round,native,True)
        assert service.get(CONTROL,issued['id'])['healthyUntil']
        with system.store.engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(batches))==1
            reference=connection.scalar(select(link_credentials.c.carrier_id))
        secret=service.secrets.get(CONTROL,reference)
        with pytest.raises(DomainError,match='cannot be bound'):
            service.secrets.update(CONTROL,reference,secret.revision,{'bindings':[Availability(projectId='project')]})
        service.secrets.archive(CONTROL,reference,secret.revision)
        assert service.get(CONTROL,issued['id'])['healthyUntil'] is None
        withdrawn=service.issue(CONTROL,a['id'],1,1,'withdraw',operation='withdraw')
        apply_all(system,service,withdrawn,native);assert service.get(CONTROL,withdrawn['id'])['confirmed']
        # A real PG row lock linearizes controller ACK with workload revocation.
        import threading
        from concurrent.futures import TimeoutError
        from platform_backend.modules.network.transport_controller import ControllerTransports
        from platform_backend.modules.network import transport_controller as controller_module
        from platform_backend.modules.network.egress_repository import Records
        from platform_backend.modules.network.tests.test_transport_delivery import jobs
        c=ControllerTransports(system.service);w,_=system.identity('ru1','svc-vpn')
        with system.store.engine.connect() as connection:
            allocation=next(item for item in Records(connection).allocations() if item['gatewayVpsId']=='ru2')
        own=c.issue(w,allocation['id'],1,0,'controller',1,1)
        job=jobs(system,own)[0];authority=c.delivery.authorize_job(job).authority
        receipt={key:authority[key] for key in ('nodeId','generation','revision','sequence','expiresAt')}
        receipt.update(linkId=allocation['id'],status='configured')
        locked=threading.Event();release=threading.Event();revoking=threading.Event()
        original=controller_module.current_scope
        def fenced(*args,**kw):
            value=original(*args,**kw)
            if threading.current_thread().name.startswith('controller-ack'):
                locked.set();assert release.wait(5)
            return value
        monkeypatch.setattr(controller_module,'current_scope',fenced)
        def revoke():revoking.set();system.workloads.repository.revoke(w['id'])
        with ThreadPoolExecutor(max_workers=1,thread_name_prefix='controller-ack') as ack_pool, ThreadPoolExecutor(max_workers=1) as revoke_pool:
            ack=ack_pool.submit(c.delivery.acknowledge,job,receipt)
            try:
                assert locked.wait(5)
                pending=revoke_pool.submit(revoke);assert revoking.wait(5)
                with pytest.raises(TimeoutError):pending.result(timeout=.2)
            finally:release.set()
            assert ack.result(timeout=5)['receipt']==receipt
            pending.result(timeout=5)
        with pytest.raises(DomainError):c.delivery.authorize_job(job,read_keys=True)

    finally:
        generator.close()
        with admin.begin() as connection:connection.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()


@pytest.mark.skipif(not os.environ.get('PLATFORM_TEST_POSTGRES_URL'),reason='Set PLATFORM_TEST_POSTGRES_URL')
@pytest.mark.parametrize('revocation',['workload','source'])
def test_postgres_discovery_real_health_and_final_token_identity_lock(tmp_path,monkeypatch,revocation):
    import threading
    from concurrent.futures import TimeoutError
    from sqlalchemy import update
    from platform_backend.modules.network import egress_service
    from platform_backend.modules.network.tests.test_transport_readiness import strict,healthy,resolve,unavailable
    from platform_backend.modules.vps.repository import hosts
    module=importlib.import_module('platform_backend.modules.network.tests.test_egress_discovery')
    admin=create_engine(os.environ['PLATFORM_TEST_POSTGRES_URL']);schema='discovery_test_'+uuid4().hex
    with admin.begin() as connection:connection.exec_driver_sql('CREATE SCHEMA '+schema)
    url=admin.url.update_query_dict({'options':'-csearch_path='+schema})
    monkeypatch.setattr(module,'Store',lambda _url,key,state_dir:Store(url,key,state_dir))
    generator=module.system.__wrapped__(tmp_path)
    try:
        system=next(generator);delivery,a,clock=strict(system)
        unavailable(system)
        issued,_,_=healthy(system,delivery,a['ru1','de'])
        first=resolve(system);assert first['validUntil']<=delivery.get(CONTROL,issued['id'])['healthyUntil']
        original=egress_service.jwt.encode;locked=threading.Event();release=threading.Event();revoking=threading.Event()
        def sign(*args,**kw):
            if threading.current_thread().name.startswith('discovery-mint'):
                locked.set();assert release.wait(5)
            return original(*args,**kw)
        monkeypatch.setattr(egress_service.jwt,'encode',sign)
        def revoke():
            revoking.set()
            if revocation=='workload':system.workloads.repository.revoke(system.workload['id'])
            else:
                with system.store.engine.begin() as connection:
                    connection.execute(update(hosts).where(hosts.c.id=='source').values(status='detached'))
        with ThreadPoolExecutor(max_workers=1,thread_name_prefix='discovery-mint') as mint_pool, ThreadPoolExecutor(max_workers=1) as revoke_pool:
            minted=mint_pool.submit(resolve,system)
            try:
                assert locked.wait(5)
                pending=revoke_pool.submit(revoke);assert revoking.wait(5)
                with pytest.raises(TimeoutError):pending.result(timeout=.2)
            finally:release.set()
            assert minted.result(timeout=5)['exitId']=='de'
            pending.result(timeout=5)
        with pytest.raises(DomainError):resolve(system)
    finally:
        generator.close()
        with admin.begin() as connection:connection.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()
