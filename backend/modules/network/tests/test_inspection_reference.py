"""Inspection references are public preparation, never network authority."""
import json
import pytest
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.modules.network.tests.test_receipt_transactions import postgres_system
from platform_backend.modules.network.tests.test_inspection_response_authority import dispatch_fixture
from platform_backend.infrastructure.vps.client import before_agent_request

@pytest.mark.parametrize('plane',['transport','relay'])
def test_reference_matches_current_inspection_without_complete_pair_validation(postgres_system,monkeypatch,plane):
 service,w,accepted,job,Native,dispatch=dispatch_fixture(postgres_system,plane)
 current=service.authorize_job(job)
 def no_full_check(*a,**kw):pytest.fail('Reference preparation performed complete pair validation')
 monkeypatch.setattr(service,'authorize',no_full_check)
 ref=service.inspection_reference(job)
 assert ref.operation=='inspect' and ref.authority==current.authority and ref.command==current.command
 assert type(ref) is not type(current)

@pytest.mark.parametrize('plane',['transport','relay'])
def test_revocation_after_reference_preparation_blocks_first_actual_io(postgres_system,monkeypatch,plane):
 service,w,accepted,job,Native,dispatch=dispatch_fixture(postgres_system,plane);native=Native(service);requests=[]
 def factory(node):
  connection=native.factory(node);request=connection.request
  def send(*a,**kw):requests.append(True);return request(*a,**kw)
  connection.request=send;postgres_system.workloads.repository.revoke(w['id']);return connection
 with pytest.raises(DomainError):dispatch(postgres_system.store,job,service=service,client_factory=factory)
 assert requests==[]

@pytest.mark.parametrize('plane',['transport','relay'])
def test_constructor_ssh_boundary_remains_fully_guarded(postgres_system,monkeypatch,plane):
 service,w,accepted,job,Native,dispatch=dispatch_fixture(postgres_system,plane);connected=[]
 def factory(node):
  postgres_system.workloads.repository.revoke(w['id'])
  before_agent_request();connected.append(True)
  pytest.fail('Simulated SSH connection reached after revoke')
 with pytest.raises(DomainError):dispatch(postgres_system.store,job,service=service,client_factory=factory)
 assert connected==[]

@pytest.mark.parametrize('plane',['transport','relay'])
def test_changed_public_reference_cannot_be_submitted(postgres_system,monkeypatch,plane):
 service,w,accepted,job,Native,dispatch=dispatch_fixture(postgres_system,plane);original=service.inspection_reference;native=Native(service);requests=[];altered=[]
 def changed(*a,**kw):
  from platform_backend.modules.network.inspection_reference import InspectionReference
  value=original(*a,**kw)
  if altered:return value
  altered.append(True);grant=value.authority;grant['sequence']+=1;return InspectionReference(grant)
 monkeypatch.setattr(service,'inspection_reference',changed)
 def factory(node):
  connection=native.factory(node);request=connection.request
  def send(*a,**kw):requests.append(True);return request(*a,**kw)
  connection.request=send;return connection
 with pytest.raises(DomainError):dispatch(postgres_system.store,job,service=service,client_factory=factory)
 assert requests==[]

@pytest.mark.parametrize('plane',['transport','relay'])
def test_reference_rejects_job_input_substitution(postgres_system,plane):
 service,w,accepted,job,Native,dispatch=dispatch_fixture(postgres_system,plane)
 body=json.loads(job['input']);body['probeId']='forged-probe'
 with pytest.raises(DomainError):service.inspection_reference({**job,'input':json.dumps(body)})


@pytest.mark.parametrize('plane',['transport','relay'])
def test_secret_writer_allows_diagnostic_but_blocks_positive_ack_until_revocation_commits(postgres_system,plane):
 from concurrent.futures import ThreadPoolExecutor,TimeoutError
 from threading import Event
 from platform_backend.modules.network.transport_credentials import link_credentials
 service,w,accepted,job,Native,dispatch=dispatch_fixture(postgres_system,plane);native=Native(service);requests=[];constructed=Event();measured=Event()
 with postgres_system.store.engine.connect() as c:ident=c.scalar(select(link_credentials.c.carrier_id))
 def factory(node):
  connection=native.factory(node);request=connection.request
  def send(*a,**kw):
   requests.append(True);result=request(*a,**kw);measured.set();return result
  connection.request=send;constructed.set();return connection
 with ThreadPoolExecutor(max_workers=1) as pool:
  with service.secrets.repository.transaction() as records:
   old=records.one(ident);records.save(old.model_copy(update={'status':'archived'}))
   ref=pool.submit(service.inspection_reference,job).result(2)
   assert ref.operation=='inspect'
   future=pool.submit(dispatch,postgres_system.store,job,service=service,client_factory=factory)
   assert constructed.wait(2) and measured.wait(2)
   with pytest.raises(TimeoutError):future.result(.2)
   assert requests==[True]
  with pytest.raises(DomainError):future.result(5)
 assert requests==[True]


@pytest.mark.parametrize('plane',['transport','relay'])
def test_expiry_after_reference_cannot_start_io(postgres_system,plane):
 service,w,accepted,job,Native,dispatch=dispatch_fixture(postgres_system,plane);native=Native(service);requests=[];clock=service.clock
 def factory(node):
  connection=native.factory(node);request=connection.request
  def send(*a,**kw):requests.append(True);return request(*a,**kw)
  connection.request=send;service.clock=lambda:clock()+3601;return connection
 with pytest.raises(DomainError):dispatch(postgres_system.store,job,service=service,client_factory=factory)
 assert requests==[]


@pytest.mark.parametrize('plane',['transport','relay'])
def test_configure_job_cannot_be_projected_as_inspection(postgres_system,plane):
 from platform_backend.modules.vps.repository import jobs
 service,w,accepted,job,Native,dispatch=dispatch_fixture(postgres_system,plane)
 with postgres_system.store.engine.connect() as c:
  rows=c.execute(select(jobs).where(jobs.c.kind==job['kind'],jobs.c.host_id==job['host_id'])).mappings().all()
 config=next(dict(row) for row in rows if json.loads(row['input'])['probeId'] is None)
 with pytest.raises(DomainError):service.inspection_reference(config)


@pytest.mark.parametrize('plane',['transport','relay'])
def test_reference_views_cannot_mutate_prepared_command(postgres_system,plane):
 service,w,accepted,job,Native,dispatch=dispatch_fixture(postgres_system,plane)
 current=service.authorize_job(job);ref=service.inspection_reference(job)
 grant=ref.authority;command=ref.command;grant['sequence']+=1;command['grant']['nodeId']='unrelated-node'
 assert ref.authority==current.authority and ref.command==current.command and ref.matches(current)
