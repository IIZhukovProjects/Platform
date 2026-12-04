"""Queue-only completion must coexist with catalog readers and freeze exact jobs."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import threading
import pytest
from platform_backend.modules.data.tests.test_infrastructure_authorization import setup, worker_job
from platform_backend.modules.network.tests.test_receipt_transactions import postgres_system
from platform_backend.modules.data.infra_worker import Context
from platform_backend.common.errors import DomainError

@pytest.mark.parametrize('operation',['success','failed-observe','checkpoint'])
def test_queue_only_write_progresses_beside_unrelated_catalog_reader(setup,operation):
 service,cluster,store=setup;_,job=worker_job(setup,threading.Event())
 with store.engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
  reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
  if operation=='checkpoint':future=pool.submit(service.repository.checkpoint,job,'replacement-encrypted-context')
  else:future=pool.submit(service.repository.finish,job,'succeeded' if operation=='success' else 'failed')
  try:
   value=future.result(2)
   if operation!='checkpoint':assert value is True
  finally:reader.rollback()
 with service.repository.authorization_transaction() as records:
  stored=records.job(job['id'])
  if operation=='checkpoint':assert stored['request']=='replacement-encrypted-context' and stored['status']=='running'
  else:assert stored['status']==('succeeded' if operation=='success' else 'failed')


def test_exact_lease_authorization_freezes_job_until_reader_finishes(setup):
 service,cluster,store=setup;_,job=worker_job(setup,threading.Event());ctx=Context(service,job,threading.Event())
 with ThreadPoolExecutor(max_workers=1) as pool:
  with ctx.read_transaction() as records:
   assert records.job(job['id'])['status']=='running'
   future=pool.submit(service.repository.finish,job,'succeeded')
   with pytest.raises(TimeoutError):future.result(.2)
  assert future.result(5)
 with pytest.raises(DomainError):
  with ctx.read_transaction():pass

@pytest.mark.parametrize('field,value',[('owner','other'),('fence',999)])
def test_stale_claim_cannot_update_checkpoint_or_completion(setup,field,value):
 service,cluster,store=setup;_,job=worker_job(setup,threading.Event());stale={**job,field:value}
 assert service.repository.finish(stale,'succeeded') is False
 with pytest.raises(DomainError):service.repository.checkpoint(stale,'forged-context')
 with service.repository.authorization_transaction() as records:
  current=records.job(job['id']);assert current['status']=='running' and current['request']==job['request']


def test_failed_apply_still_excludes_catalog_readers_and_marks_cluster_failed(setup):
 service,cluster,store=setup
 with service.repository.transaction() as records:service._enqueue(records,'service:control',cluster,'apply',{},'failed-apply')
 job=service.repository.claim('test-worker');assert job
 with store.engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
  reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
  # The hint is untrusted: the stored job action must force catalog mutation.
  future=pool.submit(service.repository.finish,{**job,'action':'observe'},'failed')
  try:
   with pytest.raises(TimeoutError):future.result(.2)
  finally:reader.rollback()
  assert future.result(5)
 with service.repository.authorization_transaction() as records:
  assert records.catalog.one('clusters',cluster.id).phase=='failed'
  assert records.job(job['id'])['status']=='failed'


def test_checkpoint_and_heartbeat_preserve_both_fields(setup):
 service,cluster,store=setup;_,job=worker_job(setup,threading.Event())
 with ThreadPoolExecutor(max_workers=2) as pool:
  a=pool.submit(service.repository.checkpoint,job,'new-encrypted-context');b=pool.submit(service.repository.heartbeat,job)
  a.result(5);assert b.result(5)
 with service.repository.authorization_transaction() as records:
  current=records.job(job['id']);assert current['request']=='new-encrypted-context' and current['lease']>=job['lease']


def test_failed_restore_rechecks_claim_after_reentering_catalog_writer(setup,monkeypatch):
 from contextlib import contextmanager
 service,cluster,store=setup
 with service.repository.transaction() as records:service._enqueue(records,'service:control',cluster,'restore',{},'failed-restore-race')
 job=service.repository.claim('test-worker');original=service.repository.transaction
 @contextmanager
 def changed():
  with original() as records:
   current=records.job(job['id']);current['fence']+=1;records.save_job(current)
  with original() as records:yield records
 monkeypatch.setattr(service.repository,'transaction',changed)
 assert service.repository.finish(job,'failed') is False
 with service.repository.authorization_transaction() as records:
  assert records.catalog.one('clusters',cluster.id).phase==cluster.phase
  assert records.job(job['id'])['status']=='running'


@pytest.mark.parametrize('status',['outcome-unknown','succeeded'])
def test_nonrunning_job_cannot_be_overwritten_by_old_claim(setup,status):
 service,cluster,store=setup;_,job=worker_job(setup,threading.Event())
 with service.repository.transaction() as records:
  current=records.job(job['id']);current['status']=status;records.save_job(current)
 assert service.repository.finish(job,'failed') is False
 with pytest.raises(DomainError):service.repository.checkpoint(job,'forged-context')
 with service.repository.authorization_transaction() as records:
  current=records.job(job['id']);assert current['status']==status and current['request']==job['request']


def test_expired_claim_cannot_update_checkpoint_or_completion(setup):
 import time
 service,cluster,store=setup;_,job=worker_job(setup,threading.Event())
 with service.repository.transaction() as records:
  current=records.job(job['id']);current['lease']=time.time()-1;records.save_job(current)
 assert service.repository.finish(job,'succeeded') is False
 with pytest.raises(DomainError):service.repository.checkpoint(job,'forged-context')
 with service.repository.authorization_transaction() as records:assert records.job(job['id'])['status']=='running'
