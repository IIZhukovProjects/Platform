"""Inspection reply may defer its typed guard to the existing atomic ACK only."""
import json
import pytest
import httpx
from sqlalchemy import select
from platform_backend.infrastructure.vps import client
from platform_backend.common.errors import DomainError
from .test_receipt_transactions import postgres_system
from .test_probe_acceptance import configured


@pytest.mark.parametrize('kind',['stock','adapter','override'])
@pytest.mark.parametrize('revoke',[False,True])
def test_deferred_typed_response_still_runs_outer_access_guard(kind,revoke):
 events=[];revoked=False
 def outer():
  events.append('outer')
  if revoked:raise PermissionError('revoked outer access')
 def typed():events.append('typed')
 def response():
  nonlocal revoked
  events.append('http');revoked=revoke;return {'status':'ready'}
 class Adapter:
  def request(self,*a):return response()
  def close(self):pass
 class Override(client.AgentClient):
  def request(self,*a):return response()
 connection=Adapter() if kind=='adapter' else Override('http://10.77.0.1:1111','fixture') if kind=='override' else client.AgentClient('http://10.77.0.1:1111','fixture')
 if kind=='stock':
  connection.client.close();connection.client=httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200,json=response())))
 try:
  with client.agent_authority_scope(outer):
   if revoke:
    with pytest.raises(PermissionError,match='outer access'):client.checked_agent_request(connection,typed,'POST','/typed-inspection',{},check_response=False)
   else:assert client.checked_agent_request(connection,typed,'POST','/typed-inspection',{},check_response=False)['status']=='ready'
  assert events==['outer','typed','http','outer']
 finally:connection.close()


def dispatch_fixture(system,plane):
 service,_,w,_,submit,_=configured(system,plane);accepted=submit('inspection-response-check',True)
 job=system.store.get_job(accepted['operations'][0]['operationId'])
 if plane=='transport':
  from .test_transport_delivery import Native
  from platform_vps_worker.transport import dispatch_transport as dispatch
 else:
  from .test_relay_delivery import Native
  from platform_vps_worker.relay import dispatch_relay as dispatch
 return service,w,accepted,job,Native,dispatch


@pytest.mark.parametrize('plane',['transport','relay'])
@pytest.mark.parametrize('queued',[False,True])
def test_inspection_keeps_current_diagnostic_guard_and_one_atomic_ack_check(postgres_system,monkeypatch,plane,queued):
 system=postgres_system;service,w,accepted,job,Native,dispatch=dispatch_fixture(system,plane)
 calls=[];acks=[];outer=[];references=[];original=service.authorize_job;ack=service.acknowledge;project=service.inspection_reference
 def authorize(*a,**kw):calls.append(True);return original(*a,**kw)
 def reference(*a,**kw):references.append(True);return project(*a,**kw)
 def acknowledge(*a,**kw):acks.append(True);return ack(*a,**kw)
 monkeypatch.setattr(service,'authorize_job',authorize);monkeypatch.setattr(service,'acknowledge',acknowledge);monkeypatch.setattr(service,'inspection_reference',reference)
 native=Native(service);first=[]
 def factory(node):
  connection=native.factory(node);request=connection.request
  def send(method,path,body=None):
   result=request(method,path,body)
   if queued and method=='POST' and not first:
    first.append(True);return {'taskId':result['taskId'],'status':'running'}
   return result
  connection.request=send;return connection
 with client.agent_authority_scope(lambda:outer.append(True)):
  dispatch(system.store,job,service=service,client_factory=factory,pause=lambda _:None)
 rpc=2 if queued else 1
 assert calls==[] and len(references)==1+rpc # preparation plus current diagnostic access at every actual I/O
 assert len(acks)==1 and len(outer)==2*rpc


@pytest.mark.parametrize('plane',['transport','relay'])
def test_controller_revoked_in_inspection_response_is_denied_by_atomic_ack(postgres_system,monkeypatch,plane):
 system=postgres_system;service,w,accepted,job,Native,dispatch=dispatch_fixture(system,plane)
 revoked=[];acks=[];ack=service.acknowledge
 def after(stage,*args):
  if stage=='receipt' and not revoked:revoked.append(True);system.workloads.repository.revoke(w['id'])
 def acknowledge(*a,**kw):acks.append(True);return ack(*a,**kw)
 monkeypatch.setattr(service,'acknowledge',acknowledge)
 native=Native(service,after=after)
 with pytest.raises(DomainError):dispatch(system.store,job,service=service,client_factory=native.factory,pause=lambda _:None)
 assert len(acks)==1
 if plane=='transport':
  from platform_backend.modules.network.transport_delivery import probes
  field=probes.c.acks
 else:
  from platform_backend.modules.network.relay_delivery import probes
  field=probes.c.ack
 with system.store.engine.connect() as c:assert json.loads(c.scalar(select(field).where(probes.c.id==accepted['probeId'])))=={}


def test_io_started_by_outer_response_guard_still_runs_all_pre_request_checks():
 events=[];received=False;nested=False
 class Adapter:
  def request(self,method,path,body=None):
   nonlocal received
   events.append('http:'+path)
   if path=='/inspection':received=True
   return {'status':'ready'}
 def outer():
  nonlocal nested
  events.append('outer')
  if received and not nested:
   nested=True
   client.checked_agent_request(Adapter(),lambda:events.append('inner'), 'GET','/nested')
 with client.agent_authority_scope(outer):
  client.checked_agent_request(Adapter(),lambda:events.append('typed'),'POST','/inspection',{},check_response=False)
 assert events.count('typed')==2 # original pre-I/O plus nested pre-I/O, never skipped by outer response phase
 assert events.count('inner')==2
 assert events.count('http:/inspection')==events.count('http:/nested')==1
