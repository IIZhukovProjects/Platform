"""Diagnostic access cannot publish health after traffic credential revocation."""
import json
import pytest
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.modules.network.tests.test_receipt_transactions import postgres_system
from platform_backend.modules.network.tests.test_inspection_response_authority import dispatch_fixture
from platform_backend.modules.network.transport_credentials import link_credentials

@pytest.mark.parametrize('plane',['transport','relay'])
@pytest.mark.parametrize('change',['archive','version','binding'])
@pytest.mark.parametrize('when',['before-rpc','after-rpc'])
def test_diagnostic_can_measure_but_revoked_traffic_authority_cannot_publish(postgres_system,monkeypatch,plane,change,when):
 service,w,accepted,job,Native,dispatch=dispatch_fixture(postgres_system,plane)
 with postgres_system.store.engine.connect() as c:ident=c.scalar(select(link_credentials.c.carrier_id))
 requests=[];acks=[];original=service.acknowledge
 def revoke():
  from platform_backend.modules.secrets.models import Availability
  with service.secrets.repository.transaction() as records:
   old=records.one(ident)
   changes={'status':'archived'} if change=='archive' else {'currentVersion':old.currentVersion+1} if change=='version' else {'bindings':[Availability(projectId='project')]}
   records.save(old.model_copy(update=changes))
 def acknowledge(*a,**kw):acks.append(True);return original(*a,**kw)
 monkeypatch.setattr(service,'acknowledge',acknowledge)
 native=Native(service)
 def factory(node):
  connection=native.factory(node);request=connection.request
  if when=='before-rpc':revoke()
  def send(*a,**kw):
   requests.append(True);result=request(*a,**kw)
   if when=='after-rpc':revoke()
   return result
  connection.request=send;return connection
 with pytest.raises(DomainError):dispatch(postgres_system.store,job,service=service,client_factory=factory,pause=lambda _:None)
 assert len(requests)==len(acks)==1
 with pytest.raises(DomainError):service.authorize_job(job)
 if plane=='transport':
  from platform_backend.modules.network.transport_delivery import probes
  field=probes.c.acks
 else:
  from platform_backend.modules.network.relay_delivery import probes
  field=probes.c.ack
 with postgres_system.store.engine.connect() as c:assert json.loads(c.scalar(select(field).where(probes.c.id==accepted['probeId'])))=={}

@pytest.mark.parametrize('plane',['transport','relay'])
def test_only_atomic_ack_uses_complete_traffic_guard(postgres_system,monkeypatch,plane):
 service,w,accepted,job,Native,dispatch=dispatch_fixture(postgres_system,plane);native=Native(service);checks=[];original=service.authorize
 def checked(*a,**kw):checks.append(True);return original(*a,**kw)
 monkeypatch.setattr(service,'authorize',checked)
 dispatch(postgres_system.store,job,service=service,client_factory=native.factory,pause=lambda _:None)
 assert len(checks)==1

@pytest.mark.parametrize('plane',['transport','relay'])
@pytest.mark.parametrize('change',['pin','identity','version'])
def test_changed_pinned_target_is_denied_before_diagnostic_io(postgres_system,plane,change):
 from platform_backend.modules.vps import repository
 service,w,accepted,job,Native,dispatch=dispatch_fixture(postgres_system,plane);native=Native(service);requests=[]
 def factory(node):
  connection=native.factory(node);request=connection.request
  if change=='pin':
   host=postgres_system.store.host(node);public=json.loads(host['public']);public['hostKeyFingerprint']='SHA256:changed-target'
   postgres_system.store.save_host(node,public=json.dumps(public))
  elif change=='identity':repository.update_agent(postgres_system.store,node,remote_identity='agent_'+'f'*32)
  else:repository.update_agent(postgres_system.store,node,observed_version='not-current')
  def send(*a,**kw):requests.append(True);return request(*a,**kw)
  connection.request=send;return connection
 with pytest.raises(DomainError):dispatch(postgres_system.store,job,service=service,client_factory=factory,pause=lambda _:None)
 assert requests==[]

@pytest.mark.parametrize('plane',['transport','relay'])
def test_bad_internal_projection_cannot_publish_positive_readiness(postgres_system,monkeypatch,plane):
 from platform_backend.modules.network.inspection_reference import InspectionReference
 service,w,accepted,job,Native,dispatch=dispatch_fixture(postgres_system,plane);native=Native(service);original=service.inspection_reference
 def changed(*a,**kw):
  grant=original(*a,**kw).authority;grant['sequence']+=1;return InspectionReference(grant)
 monkeypatch.setattr(service,'inspection_reference',changed)
 with pytest.raises(DomainError):dispatch(postgres_system.store,job,service=service,client_factory=native.factory,pause=lambda _:None)
 if plane=='transport':
  from platform_backend.modules.network.transport_delivery import probes
  field=probes.c.acks
 else:
  from platform_backend.modules.network.relay_delivery import probes
  field=probes.c.ack
 with postgres_system.store.engine.connect() as c:assert json.loads(c.scalar(select(field).where(probes.c.id==accepted['probeId'])))=={}
