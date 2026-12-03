"""Idle workers must not exclude authorization readers; real work keeps fencing."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import json
import os
import time
from uuid import uuid4
import pytest
from sqlalchemy import create_engine, insert, select
from cryptography.fernet import Fernet
from platform_backend.modules.vps.repository import Store
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.data.repository import DataRepository, clusters, infra_jobs
from platform_backend.modules.data.infra_repository import InfrastructureRepository
from platform_backend.modules.documentation.repository import DocumentationRepository


@pytest.fixture
def queue_engine(tmp_path):
    url=os.environ.get('PLATFORM_TEST_POSTGRES_URL')
    if not url:pytest.skip('Set PLATFORM_TEST_POSTGRES_URL for actual lock exclusion')
    admin=create_engine(url);schema='idle_queue_'+uuid4().hex
    with admin.begin() as c:c.exec_driver_sql('CREATE SCHEMA '+schema)
    scoped=admin.url.update_query_dict({'options':'-csearch_path='+schema})
    store=Store(scoped,Fernet.generate_key(),tmp_path)
    try:yield store.engine
    finally:
        store.engine.dispose()
        with admin.begin() as c:c.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()


@pytest.mark.parametrize('kind',['projects-schedule','projects','data-access','data-infra','documentation'])
def test_empty_poll_finishes_while_secret_authority_is_shared(queue_engine,kind):
    engine=queue_engine
    repositories={'projects':ProjectRepository(engine),'data-access':DataRepository(engine),
        'data-infra':InfrastructureRepository(engine),'documentation':DocumentationRepository(engine)}
    call=(lambda:repositories['projects'].schedule(600)) if kind=='projects-schedule' else (lambda:repositories[kind].claim('idle-check'))
    with engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        future=pool.submit(call)
        try:
            assert future.result(1)==(0 if kind=='projects-schedule' else None)
        finally:reader.rollback()
        future.result(5)


def test_actual_claim_still_waits_for_catalog_writer_exclusion(queue_engine):
    from platform_backend.modules.projects.service import ProjectService
    from platform_backend.modules.identity.permissions import Principal
    from platform_backend.infrastructure.github import normalize_url
    engine=queue_engine;repository=ProjectRepository(engine)
    service=ProjectService(repository,{'github':normalize_url});actor=Principal('queue-test-admin',True)
    project=service.create_project(actor,'Queue')
    service.add_application(actor,project.id,'App','github','https://github.com/example/test.git',None,['prod'])
    with engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        future=pool.submit(repository.claim,'real-check')
        try:
            with pytest.raises(TimeoutError):future.result(.2)
        finally:reader.rollback()
        claimed=future.result(5);assert claimed and claimed['fence']==1
    assert repository.claim('other-worker') is None


def test_unknown_infrastructure_result_remains_a_durable_cluster_barrier(queue_engine):
    engine=queue_engine;repository=InfrastructureRepository(engine);now=time.time()
    # This persisted unresolved operation is never replayed or normalized by
    # an idle poll. A later queued operation still sees the same barrier.
    unknown={'id':'unknown','clusterId':'cluster','status':'outcome-unknown','requestedAt':now,'action':'apply'}
    queued={'id':'queued','clusterId':'cluster','status':'queued','requestedAt':now+1,'action':'apply'}
    with engine.begin() as c:
        c.execute(insert(clusters).values(id='cluster',payload='{}'))
        c.execute(insert(infra_jobs).values(id='unknown',cluster_id='cluster',status='outcome-unknown',payload=json.dumps(unknown)))
    with engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        future=pool.submit(repository.claim,'idle-unknown')
        try:assert future.result(1) is None
        finally:reader.rollback()
    with engine.begin() as c:
        c.execute(insert(infra_jobs).values(id='queued',cluster_id='cluster',status='queued',payload=json.dumps(queued)))
    with engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        future=pool.submit(repository.claim,'blocked-by-unknown')
        try:assert future.result(1) is None
        finally:reader.rollback()
    with engine.connect() as c:
        saved={row.id:json.loads(row.payload) for row in c.execute(select(infra_jobs.c.id,infra_jobs.c.payload))}
    assert saved=={'unknown':unknown,'queued':queued}


def test_active_infra_cluster_is_idle_but_expired_work_keeps_writer_fencing(queue_engine):
    from sqlalchemy import update
    engine=queue_engine;repository=InfrastructureRepository(engine);now=time.time()
    running={'id':'running','clusterId':'cluster','status':'running','requestedAt':now,
             'action':'apply','lease':now+120,'owner':'original','fence':1}
    queued={'id':'queued','clusterId':'cluster','status':'queued','requestedAt':now+1,'action':'apply'}
    with engine.begin() as c:
        c.execute(insert(clusters).values(id='cluster',payload='{}'))
        for job in (running,queued):c.execute(insert(infra_jobs).values(id=job['id'],cluster_id='cluster',status=job['status'],payload=json.dumps(job)))
    with engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        future=pool.submit(repository.claim,'idle-active')
        try:assert future.result(1) is None
        finally:reader.rollback()
    # Expiry cleanup is serialized queue work and remains excluded by catalog mutations.
    running['lease']=now-1
    with engine.begin() as c:c.execute(update(infra_jobs).where(infra_jobs.c.id=='running').values(payload=json.dumps(running)))
    with engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock(721411)')
        future=pool.submit(repository.claim,'expired-worker')
        try:
            with pytest.raises(TimeoutError):future.result(.2)
        finally:reader.rollback()
        assert future.result(5) is None
    with engine.connect() as c:
        saved={row.id:json.loads(row.payload) for row in c.execute(select(infra_jobs.c.id,infra_jobs.c.payload))}
    assert saved['running']['status']=='outcome-unknown' and saved['queued']==queued


def test_runnable_infra_job_still_waits_for_catalog_writer_exclusion(queue_engine):
    engine=queue_engine;repository=InfrastructureRepository(engine)
    job={'id':'ready','clusterId':'cluster','status':'queued','requestedAt':time.time(),'action':'apply'}
    with engine.begin() as c:
        c.execute(insert(clusters).values(id='cluster',payload='{}'))
        c.execute(insert(infra_jobs).values(id='ready',cluster_id='cluster',status='queued',payload=json.dumps(job)))
    with engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock(721411)')
        future=pool.submit(repository.claim,'real-infra')
        try:
            with pytest.raises(TimeoutError):future.result(.2)
        finally:reader.rollback()
        claimed=future.result(5)
    assert claimed['id']=='ready' and claimed['owner']=='real-infra' and claimed['fence']==1
    assert repository.claim('competing-worker') is None


def test_infra_claim_and_heartbeat_progress_alongside_catalog_readers(queue_engine):
    engine=queue_engine;repository=InfrastructureRepository(engine)
    job={'id':'ready','clusterId':'cluster','status':'queued','requestedAt':time.time(),'action':'apply'}
    with engine.begin() as c:
        c.execute(insert(clusters).values(id='cluster',payload='{}'))
        c.execute(insert(infra_jobs).values(id='ready',cluster_id='cluster',status='queued',payload=json.dumps(job)))
    with engine.connect() as reader,ThreadPoolExecutor(max_workers=6) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        futures=[pool.submit(repository.claim,'worker-'+str(i)) for i in range(6)]
        try:
            claims=[f.result(3) for f in futures]
            winners=[c for c in claims if c is not None];assert len(winners)==1
            winner=winners[0];assert winner['fence']==1
            assert pool.submit(repository.heartbeat,winner).result(3) is True
            assert pool.submit(repository.heartbeat,{**winner,'fence':0}).result(3) is False
        finally:reader.rollback()
    with engine.connect() as c:
        saved=json.loads(c.scalar(select(infra_jobs.c.payload).where(infra_jobs.c.id=='ready')))
    assert saved['status']=='running' and saved['owner']==winner['owner'] and saved['fence']==1


def test_infra_heartbeat_retains_catalog_mutation_barrier_and_does_not_leak_read_scope(queue_engine):
    from platform_backend.infrastructure.database import authority_is_read
    engine=queue_engine;repository=InfrastructureRepository(engine)
    job={'id':'running','clusterId':'cluster','status':'running','requestedAt':time.time(),
         'action':'observe','lease':time.time()+120,'owner':'worker','fence':1}
    with engine.begin() as c:
        c.execute(insert(clusters).values(id='cluster',payload='{}'))
        c.execute(insert(infra_jobs).values(id='running',cluster_id='cluster',status='running',payload=json.dumps(job)))
    with engine.connect() as writer,ThreadPoolExecutor(max_workers=1) as pool:
        writer.exec_driver_sql('SELECT pg_advisory_xact_lock(721411)')
        future=pool.submit(repository.heartbeat,job)
        try:
            with pytest.raises(TimeoutError):future.result(.2)
        finally:writer.rollback()
        assert future.result(5) is True
    with engine.connect() as c:assert not authority_is_read(c)
