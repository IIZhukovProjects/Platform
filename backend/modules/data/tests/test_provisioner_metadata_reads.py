"""Real provisioner metadata reads share authority; mutations and leases fence."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event
from types import SimpleNamespace
import time
import pytest
from sqlalchemy.exc import DBAPIError
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.provisioning import ClusterProvisioner
from platform_backend.modules.data.infra_worker import Context
from platform_backend.modules.data.models import Connection, Resource
from platform_backend.modules.data.repository import now
from .test_infrastructure_authorization import setup, worker_job, postgres_system


@pytest.fixture
def prepared(setup):
    service, cluster, store = setup
    _, job = worker_job(setup, Event())
    ctx = Context(service, job, Event())
    provisioner = ClusterProvisioner.__new__(ClusterProvisioner)
    provisioner.repository = service.repository
    provisioner.service = service
    provisioner.secret = lambda ref: 'test-only-credential'
    stamp = now()
    connection = Connection(id='observation-connection', revision=1, createdAt=stamp, updatedAt=stamp,
        clusterId=cluster.id, name='Observation connection', purpose='administration',
        host='127.0.0.1', port=5432, database='postgres', tlsMode='disable', credentialRef='test-credential')
    resource = Resource(id='observation-resource', revision=1, createdAt=stamp, updatedAt=stamp,
        clusterId=cluster.id, kind='postgresql-database', name='postgres', readConnectionId=connection.id)
    with service.repository.transaction() as records:
        records.catalog.save('connections', connection, new=True)
        records.catalog.save('resources', resource, new=True)
    provisioner.health = SimpleNamespace(inspect=lambda *a, **k: {'healthy': True, 'nodes': {}},
        browser=SimpleNamespace(execute=lambda *a: None))
    return service, cluster, store, ctx, provisioner, connection


@pytest.mark.parametrize('path', ['context', 'resources', 'administration', 'health-admin', 'health-resource'])
def test_real_metadata_paths_overlap_catalog_readers(prepared, path):
    service, cluster, store, ctx, provisioner, connection = prepared
    if path in ('administration', 'health-admin'):
        cluster = cluster.model_copy(update={'adminConnectionId': connection.id})
        with service.repository.transaction() as records: records.catalog.save('clusters', cluster)
    call = {'context': lambda: provisioner.context(ctx),
            'resources': lambda: provisioner._catalog_resources(cluster.id),
            'administration': lambda: provisioner._administration(cluster),
            'health-admin': lambda: provisioner.inspect_health(ctx),
            'health-resource': lambda: provisioner.inspect_health(ctx)}[path]
    with ThreadPoolExecutor(max_workers=1) as pool, store.engine.connect() as reader:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        task = pool.submit(call)
        try: result = task.result(2)
        finally: reader.rollback()
        assert result is not None


@pytest.mark.parametrize('change', ['owner', 'fence', 'expired', 'status', 'cancelled'])
def test_metadata_context_still_denies_lost_lease(prepared, change):
    service, cluster, store, ctx, provisioner, connection = prepared
    if change == 'cancelled': ctx.cancelled.set()
    else:
        with service.repository.transaction() as records:
            job = records.job(ctx.job['id'])
            job.update({'owner': 'other'} if change == 'owner' else
                       {'fence': job['fence'] + 1} if change == 'fence' else
                       {'lease': time.time() - 1} if change == 'expired' else {'status': 'failed'})
            records.save_job(job)
    with pytest.raises(DomainError, match='lease lost'): provisioner.context(ctx)


def test_metadata_context_rejects_writes_at_database_boundary(prepared):
    _, _, _, ctx, _, _ = prepared
    with ctx.read_transaction() as records:
        with pytest.raises(DBAPIError) as error:
            records.connection.exec_driver_sql('UPDATE data_infra_jobs SET status=status WHERE false')
        assert error.value.orig.sqlstate == '25006'


def test_metadata_snapshot_excludes_catalog_mutation_until_closed(prepared):
    service, cluster, store, ctx, _, _ = prepared
    def write():
        with service.repository.transaction() as records:
            value = records.catalog.one('clusters', cluster.id)
            records.catalog.save('clusters', value.model_copy(update={'name': 'Changed after read'}))
    with ThreadPoolExecutor(max_workers=1) as pool:
        with ctx.read_transaction() as records:
            task = pool.submit(write)
            with pytest.raises(TimeoutError): task.result(.2)
            assert records.catalog.one('clusters', cluster.id).name == cluster.name
        task.result(5)


def test_context_mutations_keep_exclusive_catalog_authority(prepared):
    _, _, store, ctx, _, _ = prepared
    def mutation():
        with ctx.transaction() as records:
            return records.job(ctx.job['id'])['id']
    with ThreadPoolExecutor(max_workers=1) as pool, store.engine.connect() as reader:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        task = pool.submit(mutation)
        try:
            with pytest.raises(TimeoutError): task.result(.2)
        finally: reader.rollback()
        assert task.result(5) == ctx.job['id']


@pytest.mark.parametrize('administration', [True, False])
def test_secret_and_native_reads_start_after_metadata_scope_closes(prepared, administration):
    service, cluster, store, ctx, provisioner, connection = prepared
    if administration:
        with service.repository.transaction() as records:
            records.catalog.save('clusters', cluster.model_copy(update={'adminConnectionId': connection.id}))
    phases = []
    def outside_scope(phase):
        with store.engine.connect() as c:
            assert c.exec_driver_sql('SELECT pg_try_advisory_xact_lock(721411)').scalar_one()
        phases.append(phase)
    def secret(ref):
        outside_scope('secret')
        return 'test-only-credential'
    def native(*args, **kwargs):
        outside_scope('native')
        return {'healthy': True, 'nodes': {}}
    provisioner.secret = secret
    provisioner.health = SimpleNamespace(inspect=native, browser=SimpleNamespace(execute=native))
    assert provisioner.inspect_health(ctx)['healthy']
    assert phases == ['secret', 'native']



def real_secret_cache(prepared,postgres_system):
    from collections import OrderedDict
    import threading
    service,cluster,store,ctx,provisioner,connection=prepared
    secrets=postgres_system.service.secrets
    ident=postgres_system.config['proxies'][0]['signingSecretRef']
    metadata=secrets.get(ADMIN_METADATA,ident)
    provisioner.secrets=secrets;provisioner.cache=OrderedDict();provisioner.cache_lock=threading.RLock()
    provisioner.secret=ClusterProvisioner.secret.__get__(provisioner,ClusterProvisioner)
    connection=connection.model_copy(update={'credentialRef':ident})
    cluster=cluster.model_copy(update={'adminConnectionId':connection.id})
    with service.repository.transaction() as records:
        records.catalog.save('connections',connection);records.catalog.save('clusters',cluster)
    return provisioner,cluster,ident,metadata.currentVersion


from platform_backend.modules.identity.permissions import Principal
ADMIN_METADATA=Principal('metadata-test',True)


def test_actual_cached_admin_credential_path_never_excludes_catalog_reader(prepared,postgres_system):
    provisioner,cluster,ident,version=real_secret_cache(prepared,postgres_system)
    provisioner.cache[(ident,version)]='cached-test-credential'
    with ThreadPoolExecutor(max_workers=1) as pool:
        with postgres_system.store.engine.connect() as blocker:
            blocker.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
            task=pool.submit(provisioner._administration,cluster)
            try:
                connection,value=task.result(2)
                assert value=='cached-test-credential' and connection.credentialRef==ident
            finally:blocker.rollback()


def test_cold_admin_credential_still_requires_private_audit_writer(prepared,postgres_system):
    provisioner,cluster,ident,version=real_secret_cache(prepared,postgres_system)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with postgres_system.store.engine.connect() as blocker:
            blocker.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
            task=pool.submit(provisioner._administration,cluster)
            try:
                with pytest.raises(TimeoutError):task.result(.2)
            finally:blocker.rollback()
        connection,value=task.result(3)
        assert connection.credentialRef==ident and value==postgres_system.key
        assert provisioner.cache[(ident,version)]==value
