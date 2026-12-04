"""Selected discovery proof stays exact without validating unrelated paths."""
from platform_backend.modules.network.egress_contracts import ResolveRoute
from platform_backend.modules.network.transport_readiness import ready_links
from platform_backend.modules.network.relay_readiness import ready_paths
from platform_backend.modules.network.transport_delivery import TransportDelivery
from platform_backend.modules.network.relay_delivery import RelayDelivery
from .test_egress_discovery import system


def test_final_discovery_health_is_recomputed_for_only_the_selected_pair(system,monkeypatch):
 calls={'transport':[],'relay':[]}
 for name,plane in [('transport_health','transport'),('relay_health','relay')]:
  original=getattr(system.service,name)
  def spy(records,*,pairs=None,original=original,plane=plane):
   calls[plane].append(pairs)
   return original(records,pairs=pairs)
  monkeypatch.setattr(system.service,name,spy)
 result=system.service.resolve(system.workload,ResolveRoute(bindingId='vpn-ai'))
 selected={(result['proxyId'],result['exitId'])}
 for plane in calls:
  assert len(calls[plane])==2
  assert calls[plane][0] and selected<=calls[plane][0]
  assert calls[plane][1]==selected


def test_transport_scope_skips_other_projections_but_never_skips_latest_negative(system,monkeypatch):
 from .test_transport_readiness import strict,healthy
 from .test_transport_delivery import CONTROL
 delivery,a,_=strict(system)
 selected=a['ru1','de'];other=a['ru2','de']
 healthy(system,delivery,selected,'selected');healthy(system,delivery,other,'other')
 seen=[];original=TransportDelivery.current_health_until
 def inspect(self,c,row):
  intent=self.intent(c,row);seen.append((intent['gatewayVpsId'],intent['exitVpsId']))
  return original(self,c,row)
 monkeypatch.setattr(TransportDelivery,'current_health_until',inspect)
 def read(pairs):
  with system.service.repository.transaction(read_authority=True) as records:
   return ready_links(system.service,records,pairs=pairs)
 assert set(read({('ru1','de')}))=={('ru1','de')}
 assert seen==[('ru1','de')]
 seen.clear();assert read(set())=={} and seen==[]
 delivery.credentials.issue(CONTROL,selected['id'],selected['incarnation'],expected_sequence=1,idempotency_key='new-unconfirmed')
 assert read({('ru1','de')})=={}
 assert set(read(None))=={('ru2','de')}


def test_relay_scope_keeps_selected_validation_and_cannot_fall_back_after_withdraw(system,monkeypatch):
 from .test_relay_readiness import strict,path_ready
 data,relay,w,a,_=strict(system)
 _,selected_exit,_,_=path_ready(system,data,relay,w,a['ru1','de'],'selected')
 path_ready(system,data,relay,w,a['ru2','de'],'other')
 seen=[];original=RelayDelivery.validate_plan
 def inspect(self,c,row,**kw):
  seen.append(row['node_id']);return original(self,c,row,**kw)
 monkeypatch.setattr(RelayDelivery,'validate_plan',inspect)
 def read(pairs):
  with system.service.repository.transaction(read_authority=True) as records:
   return ready_paths(system.service,records,pairs=pairs)
 assert set(read({('ru1','de')}))=={('ru1','de')}
 assert sorted(seen)==['de','ru1']
 seen.clear();assert read(set())=={} and seen==[]
 relay.withdraw(w,selected_exit['componentId'],1,'deny-selected')
 assert read({('ru1','de')})=={}
 assert set(read(None))=={('ru2','de')}
