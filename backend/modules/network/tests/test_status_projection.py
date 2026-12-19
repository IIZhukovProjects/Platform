"""Status is metadata; computing it must not freeze permission renewals."""
from concurrent.futures import ThreadPoolExecutor
import threading
import pytest
from platform_backend.common.errors import DomainError
from .test_receipt_transactions import postgres_system
from .test_probe_acceptance import configured


def status(system, plane):
    if plane == 'wg':
        from .test_wg_forward_delivery import setup, issue
        delivery, workload, _, _, policy, _ = setup(system)
        value = issue(delivery, workload, policy)
        read = lambda: delivery.get(workload, value['id'])
    else:
        delivery, value, workload, _, _, _ = configured(system, plane)
        if plane == 'transport':
            from platform_backend.modules.network.transport_controller import ControllerTransports
            controller = ControllerTransports(system.service)
            delivery = controller.delivery
            read = lambda: controller.status(workload, value['id'])
        else:
            read = lambda: delivery.get(workload, value['id'])
    return read, delivery, workload


@pytest.mark.parametrize('plane', ['transport', 'relay', 'wg'])
@pytest.mark.parametrize('change', ['catalog', 'revoke'])
def test_status_snapshot_does_not_block_writers_and_rechecks_controller(postgres_system, monkeypatch, plane, change):
    system = postgres_system
    read, delivery, workload = status(system, plane)
    entered, release = threading.Event(), threading.Event()
    original = delivery.view
    def paused(connection, *args, **kwargs):
        assert connection.exec_driver_sql('SHOW transaction_read_only').scalar_one() == 'on'
        assert connection.exec_driver_sql('SHOW transaction_isolation').scalar_one() == 'repeatable read'
        result = original(connection, *args, **kwargs)
        assert connection.exec_driver_sql("SELECT count(*) FROM pg_locks WHERE pid=pg_backend_pid() AND (locktype IN ('advisory','tuple') OR mode='RowShareLock')").scalar_one() == 0
        entered.set()
        assert release.wait(5)
        return result
    monkeypatch.setattr(delivery, 'view', paused)
    def mutate():
        if change == 'revoke':
            system.workloads.repository.revoke(workload['id'])
        else:
            with system.service.secrets.repository.transaction() as records:
                secret = records.one(system.config['proxies'][0]['signingSecretRef'])
                records.save(secret.model_copy(update={'description': 'independent update'}))
    with ThreadPoolExecutor(max_workers=2) as pool:
        reading = pool.submit(read)
        try:
            assert entered.wait(3)
            pool.submit(mutate).result(2)
        finally:
            release.set()
        if change == 'revoke':
            with pytest.raises(DomainError):
                reading.result(5)
        else:
            assert reading.result(5)['generation'] == 1
