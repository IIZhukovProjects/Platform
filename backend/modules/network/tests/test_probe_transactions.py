"""Real PostgreSQL probe concurrency, durable ordering and authority revocation."""
import os
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import pytest
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps import repository
from platform_backend.modules.network.egress_repository import Records
from platform_backend.modules.secrets.repository import SecretRecords
from .test_transport_credentials import system, ADMIN
from .test_probe_acceptance import probe_backend, configured, job_count

pytestmark = pytest.mark.skipif(not os.environ.get('PLATFORM_TEST_POSTGRES_URL'), reason='Real PostgreSQL concurrency required')


@pytest.mark.parametrize('plane', ['transport', 'relay'])
def test_probe_creation_does_not_exclude_other_authority_readers(system, plane):
    _, _, _, _, submit, _ = configured(system, plane)
    with ThreadPoolExecutor(max_workers=1) as pool, system.store.engine.connect() as reader:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721430)')
        try:
            result = pool.submit(submit, 'shared-reader', True).result(5)
            assert result['protocol'] == 'probe-accepted-v1'
        finally:reader.rollback()


@pytest.mark.parametrize('plane', ['transport', 'relay'])
@pytest.mark.parametrize('same_key', [True, False])
def test_one_parent_serializes_idempotency_and_sequences(system, plane, same_key):
    _, _, _, _, submit, _ = configured(system, plane)
    before = job_count(system)
    def attempt(i):
        try:return submit('same' if same_key else 'distinct-'+str(i), True)
        except DomainError as error:
            assert error.code=='conflict' and str(error)=='Inspection window is full'
            return None
    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(attempt, range(4)))
    results=[value for value in outcomes if value is not None]
    assert len(results)==(4 if same_key else 2)
    ids = {value['probeId'] for value in results}
    assert len(ids) == (1 if same_key else 2)
    from platform_backend.modules.network import transport_delivery, relay_delivery
    table=(transport_delivery if plane=='transport' else relay_delivery).probes
    with system.store.engine.connect() as c:
        sequences=list(c.scalars(select(table.c.sequence).where(table.c.id.in_(ids))))
    assert len(set(sequences)) == len(ids)
    assert job_count(system) == before + len(ids)*len(results[0]['operations'])


@pytest.mark.parametrize('plane', ['transport', 'relay'])
@pytest.mark.parametrize('mutation', ['workload', 'config', 'agent', 'secret'])
def test_probe_creation_freezes_checked_authority_and_rejects_later_revocation(system, monkeypatch, plane, mutation):
    service, _, workload, _, submit, _ = configured(system, plane)
    entered, release = threading.Event(), threading.Event()
    original = service.enqueue
    def held(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)
    monkeypatch.setattr(service, 'enqueue', held)
    def revoke():
        if mutation == 'workload':system.workloads.repository.revoke(workload['id'])
        elif mutation == 'config':system.service.configure(ADMIN, system.config, 1, 'probe-config-revision')
        elif mutation == 'agent':repository.update_agent(system.store, 'ru1', desired_status='revoked')
        else:
            from platform_backend.modules.network.transport_credentials import link_credentials
            with system.store.engine.connect() as c:
                secret_id=c.execute(select(link_credentials.c.client_id)).scalar_one()
            with system.service.secrets.repository.transaction() as records:
                secret=records.one(secret_id)
                records.save(secret.model_copy(update={'status':'archived'}))
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(submit, 'before-revoke', True)
            assert entered.wait(5)
            second = pool.submit(revoke)
            with pytest.raises(TimeoutError):second.result(.2)
            release.set();first.result(5);second.result(5)
        finally:release.set()
    before = job_count(system)
    with pytest.raises(DomainError):submit('after-revoke', True)
    assert job_count(system) == before


@pytest.mark.parametrize('plane', ['transport', 'relay'])
def test_independent_probe_parents_progress_together(system, monkeypatch, plane):
    service, value, workload, _, submit, _ = configured(system, plane)
    if plane == 'transport':
        from platform_backend.modules.network.transport_controller import ControllerTransports
        from .test_transport_delivery import apply_all, Native
        controller = ControllerTransports(system.service)
        with system.store.engine.connect() as c:
            allocation = next(a for a in Records(c).allocations() if a['gatewayVpsId']=='ru2' and a['exitVpsId']=='de')
        other = controller.issue(workload, allocation['id'], allocation['incarnation'], 0, 'second-parent', 1, 1)
        apply_all(system, controller.delivery, other, Native(controller.delivery))
        other_submit = lambda: controller.status(workload, other['id'], probe_key='parallel', accepted_only=True)
    else:
        from .test_relay_delivery import run, Native
        with system.store.engine.connect() as c:
            allocation = next(a for a in Records(c).allocations() if a['gatewayVpsId']=='ru1' and a['exitVpsId']=='de')
        other = service.issue(workload, 'de', 'exit', allocation['id'], 0, 'second-parent')
        run(system, service, other, Native(service))
        other_submit = lambda: service.probe(workload, other['id'], 'parallel', accepted_only=True)
    entered, release = threading.Event(), threading.Event()
    original = service.enqueue
    def held(*args, **kwargs):
        parent = args[2] if plane == 'transport' else args[2]['id']
        if parent == value['id']:
            entered.set();assert release.wait(10)
        return original(*args, **kwargs)
    monkeypatch.setattr(service, 'enqueue', held)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(submit, 'parallel', True);assert entered.wait(5)
            second = pool.submit(other_submit)
            assert second.result(5)['deliveryId']==other['id']
            release.set();assert first.result(5)['deliveryId']==value['id']
        finally:release.set()


@pytest.mark.parametrize('plane', ['transport', 'relay'])
def test_probe_outbox_never_reveals_private_keys(system, monkeypatch, plane):
    service, _, _, _, submit, _ = configured(system, plane)
    monkeypatch.setattr(service.secrets, 'reveal', lambda *args, **kwargs: pytest.fail('Probe revealed a private key'))
    assert submit('public-probe', True)['protocol']=='probe-accepted-v1'


@pytest.mark.parametrize('plane', ['transport', 'relay'])
def test_probe_rejects_unassigned_controller_before_parent_existence_lookup(system, plane):
    service, _, _, _, _, _ = configured(system, plane)
    wrong, _ = system.identity('source', 'svc-ai')
    with pytest.raises(DomainError) as error:
        if plane == 'transport':
            from platform_backend.modules.network.transport_controller import ControllerTransports
            ControllerTransports(system.service).status(wrong, 'missing-delivery', probe_key='denied', accepted_only=True)
        else:service.probe(wrong, 'missing-delivery', 'denied', accepted_only=True)
    assert error.value.code=='forbidden'
