"""One frozen pair check per readiness read, never cross-request authority reuse."""
from concurrent.futures import ThreadPoolExecutor,TimeoutError
from threading import Event
import pytest
from sqlalchemy import select
from platform_backend.modules.network.relay_readiness import ready_paths
from platform_backend.modules.network.transport_credentials import TransportCredentials,link_credentials
from .test_receipt_transactions import postgres_system
from .test_relay_readiness import strict,path_ready
from .test_egress_discovery import ADMIN


def prepared(system):
 data,relay,w,a,clock=strict(system);path_ready(system,data,relay,w,a['ru1','de'])
 return data,a,clock


def read(system):
 with system.service.repository.transaction(read_authority=True) as records:
  return ready_paths(system.service,records,pairs={('ru1','de')})


def reference(system,allocation):
 with system.store.engine.connect() as c:return c.scalar(select(link_credentials.c.carrier_id).where(link_credentials.c.link_id==allocation['id']))


def test_readiness_checks_shared_pair_metadata_once_per_transaction(postgres_system,monkeypatch):
 system=postgres_system;prepared(system);calls=[];original=TransportCredentials.checked_context
 def checked(self,*a,**kw):calls.append(True);return original(self,*a,**kw)
 monkeypatch.setattr(TransportCredentials,'checked_context',checked)
 assert set(read(system))=={('ru1','de')}
 assert len(calls)==1


def test_pair_reuse_cannot_survive_a_committed_credential_revocation(postgres_system):
 system=postgres_system;data,a,_=prepared(system)
 assert set(read(system))=={('ru1','de')}
 ident=reference(system,a['ru1','de']);secret=data.secrets.get(ADMIN,ident);data.secrets.archive(ADMIN,ident,secret.revision)
 assert read(system)=={}


def test_readiness_still_excludes_credential_writer_until_snapshot_is_closed(postgres_system,monkeypatch):
 system=postgres_system;data,a,_=prepared(system);ident=reference(system,a['ru1','de']);secret=data.secrets.get(ADMIN,ident)
 entered=Event();release=Event();original=TransportCredentials.checked_context
 def checked(self,*args,**kw):
  result=original(self,*args,**kw)
  if not entered.is_set():entered.set();assert release.wait(5)
  return result
 monkeypatch.setattr(TransportCredentials,'checked_context',checked)
 with ThreadPoolExecutor(max_workers=2) as pool:
  reading=pool.submit(read,system)
  try:
   assert entered.wait(3);writing=pool.submit(data.secrets.archive,ADMIN,ident,secret.revision)
   with pytest.raises(TimeoutError):writing.result(.2)
  finally:release.set()
  assert set(reading.result(5))=={('ru1','de')};writing.result(5)
 assert read(system)=={}


@pytest.mark.parametrize('seconds',[31,3601])
def test_metadata_reuse_never_extends_health_or_transport_deadline(postgres_system,monkeypatch,seconds):
 system=postgres_system;_,_,clock=prepared(system);original=TransportCredentials.checked_context;advanced=[]
 def checked(self,*args,**kw):
  result=original(self,*args,**kw)
  if not advanced:clock[0]+=seconds;advanced.append(True)
  return result
 monkeypatch.setattr(TransportCredentials,'checked_context',checked)
 assert read(system)=={}
