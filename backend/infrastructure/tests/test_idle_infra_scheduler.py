"""Scheduler negative polls must not exclude VPN authority; due work stays fenced."""
from concurrent.futures import ThreadPoolExecutor,TimeoutError
from datetime import timedelta
from types import SimpleNamespace
import json,time
import pytest
from sqlalchemy import insert
from .test_idle_queue_polls import queue_engine
from platform_backend.modules.data.repository import now,infra_jobs
from platform_backend.modules.data.catalog import Cluster
from platform_backend.modules.data.infrastructure_models import BackupPolicy
from platform_backend.modules.data.infra_repository import InfrastructureRepository
from platform_backend.modules.data.infrastructure import InfrastructureService


def system(engine, *, phase='draft', management='managed', recent=False, policy=None, unknown=False):
    repository=InfrastructureRepository(engine);stamp=now()
    cluster=Cluster(id='scheduler-cluster',revision=1,createdAt=stamp,updatedAt=stamp,
        name='Scheduler QA',kind='postgresql',engine='postgresql',management=management,
        phase=phase,lastObservedAt=stamp if recent else None)
    with repository.transaction() as records:
        records.catalog.save('clusters',cluster,new=True)
        if policy is not None:
            records.save('policies',BackupPolicy(id='scheduler-policy',revision=1,createdAt=stamp,updatedAt=stamp,
                clusterId=cluster.id,enabled=policy!='disabled',targetIds=['scheduler-target'],
                nextRunAt=stamp+timedelta(days=1) if policy=='future' else stamp-timedelta(seconds=1)),new=True)
        if unknown:
            records.connection.execute(insert(infra_jobs).values(id='scheduler-unknown',cluster_id=cluster.id,status='outcome-unknown',
                payload=json.dumps({'id':'scheduler-unknown','clusterId':cluster.id,'status':'outcome-unknown','requestedAt':time.time(),'action':'apply'})))
    service=InfrastructureService(repository,None,SimpleNamespace(encrypt=lambda value:'qa-encrypted-request'))
    return service,cluster


@pytest.mark.parametrize('case',['empty','draft','recent','unknown','external','disabled','future'])
def test_idle_schedule_finishes_while_catalog_authority_is_shared(queue_engine,case):
    if case=='empty':service=InfrastructureService(InfrastructureRepository(queue_engine),None,None)
    else:
        service,_=system(queue_engine,phase='ready' if case in ('recent','unknown','external') else 'draft',
            management='external' if case=='external' else 'managed',recent=case=='recent',
            policy=case if case in ('disabled','future') else None,unknown=case=='unknown')
    with queue_engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        future=pool.submit(service.schedule)
        try:assert future.result(1) is None
        finally:reader.rollback()
        future.result(5)
    with service.repository.transaction() as records:
        assert len(records.jobs())==(1 if case=='unknown' else 0)


@pytest.mark.parametrize('kind',['backup','observe'])
def test_due_scheduler_keeps_catalog_writer_barrier_and_single_enqueue(queue_engine,kind):
    service,cluster=system(queue_engine,phase='ready',recent=kind=='backup',policy='due' if kind=='backup' else None)
    with queue_engine.connect() as reader,ThreadPoolExecutor(max_workers=3) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        futures=[pool.submit(service.schedule) for _ in range(3)]
        try:
            for f in futures:
                with pytest.raises(TimeoutError):f.result(.15)
        finally:reader.rollback()
        for f in futures:f.result(5)
    with service.repository.transaction() as records:
        jobs=records.jobs();assert len(jobs)==1 and jobs[0]['action']==kind
        assert records.catalog.one('clusters',cluster.id).generation==1
        if kind=='backup':assert records.one('policies','scheduler-policy').nextRunAt>now()


def test_scheduler_positive_hint_cannot_bypass_later_cluster_change(queue_engine,monkeypatch):
    service,cluster=system(queue_engine,phase='ready');original=service.repository.schedule_pending
    def hint():
        value=original();assert value
        with service.repository.transaction() as records:
            records.catalog.save('clusters',cluster.model_copy(update={'phase':'stopped'}))
        return value
    monkeypatch.setattr(service.repository,'schedule_pending',hint)
    service.schedule()
    with service.repository.transaction() as records:assert records.jobs()==[]


def test_due_backup_on_inactive_cluster_still_advances_schedule(queue_engine):
    service,_=system(queue_engine,phase='stopped',policy='due')
    service.schedule()
    with service.repository.transaction() as records:
        assert records.jobs()==[]
        assert records.one('policies','scheduler-policy').nextRunAt>now()


def test_scheduler_positive_hint_rechecks_disabled_backup_policy(queue_engine,monkeypatch):
    service,_=system(queue_engine,phase='ready',recent=True,policy='due');original=service.repository.schedule_pending
    def hint():
        value=original();assert value
        with service.repository.transaction() as records:
            policy=records.one('policies','scheduler-policy')
            records.save('policies',policy.model_copy(update={'enabled':False}))
        return value
    monkeypatch.setattr(service.repository,'schedule_pending',hint)
    service.schedule()
    with service.repository.transaction() as records:assert records.jobs()==[]
