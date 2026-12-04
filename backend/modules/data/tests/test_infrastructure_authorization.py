"""Real infrastructure worker metadata preflight does not exclude catalog readers."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import threading
import pytest
from sqlalchemy.exc import DBAPIError
from platform_backend.modules.network.tests.test_receipt_transactions import postgres_system
from platform_backend.modules.data.repository import DataRepository
from platform_backend.modules.data.infra_repository import InfrastructureRepository
from platform_backend.modules.data.service import DataService, InfrastructureService, InfrastructureWorker
from platform_backend.modules.identity.permissions import Principal

ADMIN = Principal('admin', True)


@pytest.fixture
def setup(postgres_system):
    store = postgres_system.store
    data = DataService(DataRepository(store.engine), store.encrypt, store.decrypt, lambda *args: None)
    service = InfrastructureService(InfrastructureRepository(store.engine), data, store)
    cluster = data.create_cluster(ADMIN, dict(name='PG authorization',kind='postgresql',engine='postgresql',
        management='managed',profile='ha',bindings=[]))
    return service, cluster, store


class Handlers:
    def __init__(self, observe):
        self.observe = observe
    def __getattr__(self, name):
        def unexpected(*args):
            pytest.fail('Unexpected infrastructure handler: '+name)
        return unexpected


def worker_job(setup, reached, actor='service:observe'):
    service, cluster, store = setup
    with service.repository.transaction() as records:
        service._enqueue(records, actor, cluster, 'observe', {}, 'owned-authorization-test')
    job = service.repository.claim('test-worker')
    assert job is not None
    handlers = Handlers(lambda ctx: reached.set())
    worker = InfrastructureWorker(service, lambda user: Principal(user, False), handlers, handlers)
    return worker, job


def test_actual_worker_preflight_progresses_beside_catalog_reader(setup):
    service, cluster, store = setup; reached = threading.Event()
    worker, job = worker_job(setup, reached)
    with ThreadPoolExecutor(max_workers=1) as pool, store.engine.connect() as holder:
        holder.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        task = pool.submit(worker._execute, job)
        try:
            assert reached.wait(2), 'Pure permission preflight waited for catalog reader'
        finally:
            holder.rollback()
        assert task.result(5)
    with service.repository.transaction() as records:
        assert records.job(job['id'])['status'] == 'succeeded'


def test_preflight_holds_shared_catalog_authority_against_writer(setup):
    service, cluster, store = setup; entered = threading.Event()
    def write():
        with service.repository.transaction() as records:
            entered.set()
            row = records.catalog.one('clusters', cluster.id)
            records.catalog.save('clusters', row.model_copy(update={'name': 'renamed'}))
    with ThreadPoolExecutor(max_workers=1) as pool:
        with service.repository.authorization_transaction() as records:
            assert records.catalog.one('clusters', cluster.id).name == cluster.name
            future = pool.submit(write)
            with pytest.raises(TimeoutError):
                future.result(.2)
            assert not entered.is_set()
        future.result(5)
    assert entered.is_set()


def test_authorization_scope_is_database_read_only(setup):
    service, cluster, store = setup
    with service.repository.authorization_transaction() as records:
        assert records.connection.exec_driver_sql('SHOW transaction_read_only').scalar_one() == 'on'
        with pytest.raises(DBAPIError) as error:
            records.connection.exec_driver_sql('UPDATE data_infra_jobs SET status=status WHERE false')
        assert getattr(error.value.orig, 'sqlstate', None) == '25006'


def test_real_worker_still_rejects_unprivileged_actor(setup):
    service, cluster, store = setup; reached = threading.Event()
    worker, job = worker_job(setup, reached, actor='ordinary-user')
    assert worker._execute(job)
    assert not reached.is_set()
    with service.repository.transaction() as records:
        assert records.job(job['id'])['status'] == 'failed'
