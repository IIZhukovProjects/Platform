"""Inventory hints must not hold traffic authority while computing statuses."""
from concurrent.futures import ThreadPoolExecutor
import threading
import pytest
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from .test_receipt_transactions import postgres_system
from .test_probe_acceptance import configured


def inventory(system,plane):
 if plane=='wg':
  from .test_wg_forward_delivery import setup,issue
  service,w,_,_,policy,_=setup(system);issue(service,w,policy)
  return lambda:service.inventory(w),service,w
 delivery,_,w,_,_,_=configured(system,plane)
 if plane=='transport':
  from platform_backend.modules.network.transport_controller import ControllerTransports
  service=ControllerTransports(system.service)
  return lambda:service.inventory(w),service.delivery,w
 return lambda:delivery.inventory(w),delivery,w


@pytest.mark.parametrize('plane',['transport','relay','wg'])
def test_inventory_read_does_not_hold_catalog_writer(postgres_system,monkeypatch,plane):
 system=postgres_system;read,delivery,w=inventory(system,plane);entered=threading.Event();release=threading.Event();original=delivery.view
 def paused(*args,**kwargs):
  result=original(*args,**kwargs);entered.set();assert release.wait(5);return result
 monkeypatch.setattr(delivery,'view',paused)
 def write():
  repository=system.service.secrets.repository
  with repository.transaction() as records:
   ident=system.config['proxies'][0]['signingSecretRef'];secret=records.one(ident)
   records.save(secret.model_copy(update={'description':'unrelated metadata update'}))
 with ThreadPoolExecutor(max_workers=2) as pool:
  reading=pool.submit(read)
  try:
   assert entered.wait(3);pool.submit(write).result(1)
  finally:release.set()
  assert reading.result(5)['generation']==1


@pytest.mark.parametrize('plane',['transport','relay','wg'])
def test_revoked_controller_cannot_receive_a_computed_snapshot(postgres_system,monkeypatch,plane):
 system=postgres_system;read,delivery,w=inventory(system,plane);entered=threading.Event();release=threading.Event();original=delivery.view
 def paused(*args,**kwargs):
  result=original(*args,**kwargs);entered.set();assert release.wait(5);return result
 monkeypatch.setattr(delivery,'view',paused)
 with ThreadPoolExecutor(max_workers=2) as pool:
  reading=pool.submit(read)
  try:
   assert entered.wait(3)
   pool.submit(system.workloads.repository.revoke,w['id']).result(1)
  finally:release.set()
  with pytest.raises(DomainError):reading.result(5)


def test_projection_is_repeatable_read_without_row_or_advisory_locks(postgres_system):
 from platform_backend.infrastructure.database import inventory_projection,authority_advisory_lock
 from platform_backend.modules.secrets.repository import secrets
 system=postgres_system;ident=system.config['proxies'][0]['signingSecretRef']
 with ThreadPoolExecutor(max_workers=1) as pool:
  with inventory_projection(system.store.engine) as c:
   assert c.exec_driver_sql('SHOW transaction_read_only').scalar_one()=='on'
   assert c.exec_driver_sql('SHOW transaction_isolation').scalar_one()=='repeatable read'
   authority_advisory_lock(c,721411)
   query=select(secrets.c.payload).where(secrets.c.id==ident).with_for_update(read=True)
   before=c.scalar(query)
   def write():
    with system.service.secrets.repository.transaction() as r:
     value=r.one(ident);r.save(value.model_copy(update={'description':'writer committed'}))
   pool.submit(write).result(1)
   assert c.scalar(query)==before
 assert system.service.secrets.get(__import__('platform_backend.modules.identity.permissions',fromlist=['Principal']).Principal('admin',True),ident).description=='writer committed'


@pytest.mark.parametrize('unsafe',['write','ciphertext','raw-lock','raw-try-lock','raw-row-lock','readwrite'])
def test_projection_rejects_writes_private_values_and_advisory_sql(postgres_system,unsafe):
 from platform_backend.infrastructure.database import inventory_projection
 from platform_backend.modules.secrets.repository import secrets,versions
 from sqlalchemy import update
 with pytest.raises(ValueError):
  with inventory_projection(postgres_system.store.engine) as c:
   if unsafe=='write':c.execute(update(secrets).values(payload='must not persist'))
   elif unsafe=='ciphertext':c.execute(select(versions.c.ciphertext))
   elif unsafe=='raw-lock':c.exec_driver_sql('SELECT pg_advisory_xact_lock(721411)')
   elif unsafe=='raw-try-lock':c.exec_driver_sql('SELECT pg_try_advisory_xact_lock(721411)')
   elif unsafe=='raw-row-lock':c.exec_driver_sql('SELECT id FROM managed_secrets FOR SHARE')
   else:c.exec_driver_sql('SET TRANSACTION READ WRITE')


def test_projection_cleanup_restores_normal_authority_row_locks(postgres_system):
 from platform_backend.infrastructure.database import inventory_projection,authority_transaction,authority_advisory_lock,inventory_projection_active
 from platform_backend.modules.secrets.repository import secrets
 system=postgres_system
 query=select(secrets.c.id).with_for_update(read=True)
 with inventory_projection(system.store.engine) as c:c.execute(query).all()
 with ThreadPoolExecutor(max_workers=1) as pool:
  with authority_transaction(system.store.engine,read_authority=True) as c:
   assert c.exec_driver_sql('SHOW transaction_read_only').scalar_one()=='off'
   assert c.exec_driver_sql('SHOW transaction_isolation').scalar_one()==system.store.engine.dialect.default_isolation_level.lower()
   assert not inventory_projection_active(c)
   authority_advisory_lock(c,721411)
   assert c.exec_driver_sql("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND pid=pg_backend_pid() AND objid=721411 AND granted").scalar_one()==1
   locked=c.execute(query).all()
   assert locked
   from concurrent.futures import TimeoutError
   payload=c.scalar(select(secrets.c.payload).where(secrets.c.id==locked[0][0]))
   def writer():
    from sqlalchemy import update
    # No advisory lock here: prove the original reused SELECT still acquires
    # actual row locks after projection and compiled-cache reuse.
    with system.store.engine.begin() as writer:
     writer.execute(update(secrets).where(secrets.c.id==locked[0][0]).values(payload=payload))
   task=pool.submit(writer)
   with pytest.raises(TimeoutError):task.result(.2)
  task.result(2)


@pytest.mark.parametrize('plane',['transport','relay','wg'])
def test_projection_preserves_public_inventory_fields_for_an_unchanged_world(postgres_system,monkeypatch,plane):
 from platform_backend.modules.network import inventory_projection as module
 from platform_backend.modules.vps.control_routes import transaction
 from platform_backend.modules.network.transport_controller import current_scope
 read,_,_=inventory(postgres_system,plane)
 actual=module.controller_inventory
 def frozen(service,w,build):
  with transaction(service.store,read_authority=True) as c:return build(c,current_scope(service,c,w))
 monkeypatch.setattr(module,'controller_inventory',frozen);old=read()
 monkeypatch.setattr(module,'controller_inventory',actual);new=read()
 for value in (old,new):assert 0<value['validUntil']-value['issuedAt']<=30.001
 assert {k:v for k,v in new.items() if k not in ('issuedAt','validUntil')}=={k:v for k,v in old.items() if k not in ('issuedAt','validUntil')}
