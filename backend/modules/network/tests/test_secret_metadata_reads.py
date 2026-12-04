"""Pure secret metadata reads share catalog authority, without caching/reveal/audit."""
from concurrent.futures import ThreadPoolExecutor,TimeoutError
import threading
import pytest
from sqlalchemy import create_engine,event
from sqlalchemy.exc import DBAPIError
from platform_backend.infrastructure.database import authority_is_read
from .test_receipt_transactions import postgres_system
from .test_egress_discovery import ADMIN


def reference(system):
 return system.service.repository,system.service.secrets,system.config['proxies'][0]['signingSecretRef']


def test_metadata_get_overlaps_an_existing_catalog_reader(postgres_system):
 _,service,ident=reference(postgres_system)
 with ThreadPoolExecutor(max_workers=1) as pool:
  with postgres_system.store.engine.connect() as blocker:
   blocker.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
   try:assert pool.submit(service.get,ADMIN,ident).result(2).id==ident
   finally:blocker.rollback()


def test_metadata_get_uses_one_readonly_connection_and_rolls_back(postgres_system):
 _,service,ident=reference(postgres_system);original=service.repository.engine
 engine=create_engine(original.url,pool_size=1,max_overflow=0,pool_timeout=.2)
 modes=[];sql=[];checkouts=[];commits=[];rollbacks=[]
 def before(c,cursor,statement,*args):
  sql.append(statement)
  if statement.lstrip().startswith('SELECT managed_secrets'):modes.append(authority_is_read(c))
 event.listen(engine,'before_cursor_execute',before);event.listen(engine,'checkout',lambda *a:checkouts.append(True))
 event.listen(engine,'commit',lambda *a:commits.append(True));event.listen(engine,'rollback',lambda *a:rollbacks.append(True))
 service.repository.engine=engine
 try:
  assert service.get(ADMIN,ident).id==ident
  assert len(checkouts)==len(rollbacks)==1 and not commits
  assert modes==[True]
  assert sum('pg_advisory_xact_lock_shared' in s for s in sql)==1
  assert not any('pg_advisory_xact_lock(' in s or s.lstrip().startswith(('INSERT','UPDATE','DELETE')) for s in sql)
 finally:service.repository.engine=original;engine.dispose()


@pytest.mark.parametrize('change',['archive','new-version'])
def test_metadata_writer_waits_for_projection_then_next_get_sees_committed_change(postgres_system,monkeypatch,change):
 _,service,ident=reference(postgres_system);entered=threading.Event();release=threading.Event();started=threading.Event()
 visible=service._visible
 def pause(*args):
  value=visible(*args);entered.set();assert release.wait(5);return value
 monkeypatch.setattr(service,'_visible',pause)
 def write():
  started.set()
  with service.repository.transaction() as records:
   current=records.one(ident)
   records.save(current.model_copy(update={'status':'archived'} if change=='archive' else {'currentVersion':current.currentVersion+1}))
 with ThreadPoolExecutor(max_workers=2) as pool:
  reading=pool.submit(service.get,ADMIN,ident)
  try:
   assert entered.wait(3);writing=pool.submit(write);assert started.wait(3)
   with pytest.raises(TimeoutError):writing.result(.2)
  finally:release.set()
  before=reading.result(5);writing.result(5)
 after=service.get(ADMIN,ident)
 assert after.status=='archived' if change=='archive' else after.currentVersion==before.currentVersion+1


def test_pure_metadata_scope_cannot_write_and_does_not_leak_readonly_to_writer(postgres_system):
 _,service,ident=reference(postgres_system);repository=service.repository
 with pytest.raises(DBAPIError):
  with repository.read_transaction() as records:
   assert records.connection.exec_driver_sql('SHOW transaction_read_only').scalar_one()=='on'
   records.save(records.one(ident).model_copy(update={'description':'must roll back'}))
 assert service.get(ADMIN,ident).description!='must roll back'
 with repository.transaction() as records:
  assert records.connection.exec_driver_sql('SHOW transaction_read_only').scalar_one()=='off'
  assert not authority_is_read(records.connection)
  records.save(records.one(ident).model_copy(update={'description':'normal writer'}))
 assert service.get(ADMIN,ident).description=='normal writer'
