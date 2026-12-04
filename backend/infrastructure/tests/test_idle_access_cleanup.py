"""Idle result retention must not exclude VPN readers; actual expiry stays fenced."""
from concurrent.futures import ThreadPoolExecutor,TimeoutError
from datetime import timedelta
from types import SimpleNamespace
import threading,time
import pytest
from sqlalchemy import insert,select,update,event
from .test_idle_queue_polls import queue_engine
from platform_backend.modules.data.repository import DataRepository,clusters,resources,jobs,now
from platform_backend.modules.data.catalog import AccessJob
from platform_backend.modules.data.access import AccessWorker


def saved(engine,*,expired=True,result='opaque-result',expiry=True):
    stamp=now();deadline=stamp+timedelta(seconds=-60 if expired else 3600)
    job=AccessJob(id='cleanup-job',resourceId='cleanup-resource',actorId='qa-user',action='query',write=False,
        status='succeeded',requestedAt=stamp-timedelta(minutes=2),finishedAt=stamp-timedelta(minutes=1),
        expiresAt=deadline if expiry else None,resultAvailable=result is not None)
    with engine.begin() as c:
        c.execute(insert(clusters).values(id='cleanup-cluster',payload='{}'))
        c.execute(insert(resources).values(id='cleanup-resource',cluster_id='cleanup-cluster',payload='{}'))
        c.execute(insert(jobs).values(id=job.id,resource_id=job.resourceId,payload=job.model_dump_json(),status=job.status,
            requested=time.time()-120,digest='qa-digest',input='opaque-input',result=result,expires=deadline.timestamp() if expiry else None))
    return job


@pytest.mark.parametrize('case',['empty','full-idle-tick','future','null-result','null-expiry'])
def test_idle_cleanup_progresses_with_shared_catalog_authority(queue_engine,case):
    repository=DataRepository(queue_engine)
    if case not in ('empty','full-idle-tick'):saved(queue_engine,expired=case!='future',result=None if case=='null-result' else 'opaque-result',expiry=case!='null-expiry')
    call=repository.cleanup
    if case=='full-idle-tick':call=AccessWorker(SimpleNamespace(repository=repository),None,None,None).tick
    with queue_engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        future=pool.submit(call)
        try:assert future.result(1) is (False if case=='full-idle-tick' else None)
        finally:reader.rollback()
        future.result(5)


def test_expired_result_waits_for_catalog_readers_and_clears_only_retained_data(queue_engine):
    repository=DataRepository(queue_engine);job=saved(queue_engine)
    with queue_engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        future=pool.submit(repository.cleanup)
        try:
            with pytest.raises(TimeoutError):future.result(.2)
        finally:reader.rollback()
        future.result(5)
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        try:assert pool.submit(repository.cleanup).result(1) is None
        finally:reader.rollback()
    with queue_engine.connect() as c:
        row=c.execute(select(jobs).where(jobs.c.id==job.id)).mappings().one()
        assert row['result'] is None and row['input'] is None
        assert AccessJob.model_validate_json(row['payload'])==job.model_copy(update={'resultAvailable':False})
        assert row['status']=='succeeded' and row['fence']==0 and row['digest']=='qa-digest'


def test_cleanup_rechecks_expiry_after_waiting_for_catalog_writer(queue_engine):
    repository=DataRepository(queue_engine);job=saved(queue_engine);waiting=threading.Event()
    def before(c,cur,statement,*args):
        if statement=='SELECT pg_advisory_xact_lock(721411)' and threading.current_thread().name.startswith('cleanup-race'):waiting.set()
    event.listen(queue_engine,'before_cursor_execute',before)
    try:
        with queue_engine.connect() as writer,ThreadPoolExecutor(max_workers=1,thread_name_prefix='cleanup-race') as pool:
            writer.exec_driver_sql('SELECT pg_advisory_xact_lock(721411)')
            future=pool.submit(repository.cleanup)
            try:
                assert waiting.wait(3),'Cleanup did not reach locked recheck after finding expired result'
                writer.execute(update(jobs).where(jobs.c.id==job.id).values(expires=time.time()+3600))
            finally:writer.commit()
            future.result(5)
        with queue_engine.connect() as c:
            row=c.execute(select(jobs).where(jobs.c.id==job.id)).mappings().one()
            assert row['result']=='opaque-result' and row['input']=='opaque-input'
            assert AccessJob.model_validate_json(row['payload']).resultAvailable
    finally:event.remove(queue_engine,'before_cursor_execute',before)
