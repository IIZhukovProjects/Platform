"""Validate chosen route deeply; ranking hints can never grant access."""
from contextlib import contextmanager
import pytest
from platform_backend.modules.network.tests.test_receipt_transactions import postgres_system
from platform_backend.modules.network.tests.test_relay_readiness import strict,path_ready,resolve
from platform_backend.modules.network.relay_delivery import RelayDelivery,public_plan
from platform_backend.modules.network.egress_routing import Exit,ExitState,Proxy,RoutePolicy,RouteSession,RouteUnavailable,select_route


def prepared(system):
 data,relay,w,allocations,clock=strict(system)
 for node in ('ru1','ru2'):path_ready(system,data,relay,w,allocations[node,'de'],key='lazy-'+node)
 return data,relay,w,allocations,clock


def track_initial(system,monkeypatch):
 phase=[False];calls=[];original=system.service.repository.discovery_transaction;validate=RelayDelivery.validate_plan
 @contextmanager
 def transaction(**kw):
  phase[0]=not kw.get('read_authority',False)
  try:
   with original(**kw) as records:yield records
  finally:phase[0]=False
 def checked(self,c,row,**kw):
  if phase[0]:calls.append((row['node_id'],public_plan(row).grant['role']))
  return validate(self,c,row,**kw)
 monkeypatch.setattr(system.service.repository,'discovery_transaction',transaction);monkeypatch.setattr(RelayDelivery,'validate_plan',checked)
 return phase,calls


def test_healthy_discovery_does_not_load_unselected_authority_graph(postgres_system,monkeypatch):
 system=postgres_system;prepared(system);phase,calls=track_initial(system,monkeypatch)
 result=resolve(system)
 assert result['exitId']=='de' and len(calls)==2
 assert set(calls)=={(result['proxyId'],'proxy'),('de','exit')}


def test_pinned_bad_path_uses_other_proxy_to_same_exit(postgres_system,monkeypatch):
 system=postgres_system;data,relay,w,allocations,clock=prepared(system);first=resolve(system)
 proxy=next(c for c in relay.inventory(w)['components'] if c['nodeId']==first['proxyId'] and c['role']=='proxy')
 relay.withdraw(w,proxy['componentId'],proxy['sequence'],'lazy-withdraw')
 phase,calls=track_initial(system,monkeypatch);attempts=[];transport=system.service.transport_health
 def health(records,**kw):
  if phase[0]:attempts.append(kw.get('pairs'))
  return transport(records,**kw)
 monkeypatch.setattr(system.service,'transport_health',health)
 result=resolve(system,routeSessionId=first['routeSessionId'])
 assert result['exitId']==first['exitId'] and result['proxyId']!=first['proxyId']
 # An alternate signer requires a separate committed audit read. Repeat
 # native verification on the new transaction; never reuse previous proof.
 assert len(attempts)==4 and all(len(pairs)==1 for pairs in attempts)
 assert attempts==[{(first['proxyId'],'de')},{(result['proxyId'],'de')}]*2


def test_lazy_ranking_matches_exhaustive_verified_policy_for_every_edge_subset():
 from platform_backend.modules.network.discovery_selection import verified_route
 edges=[('ru1','de'),('ru1','nl'),('ru2','de'),('ru2','nl')]
 hints=(Proxy('ru1',frozenset(('de','nl')),score=3),Proxy('ru2',frozenset(('de','nl')),score=1),Proxy('forbidden',frozenset(('de','nl','denied')),score=-100))
 sessions=(None,RouteSession('s','b','de','ru1',100),RouteSession('s','b','nl','ru2',100),RouteSession('s','b','de','ru1',0))
 for mask in range(16):
  healthy={pair for i,pair in enumerate(edges) if mask&(1<<i)}
  actual=tuple(Proxy(p.id,frozenset(e for n,e in healthy if n==p.id),score=p.score) for p in hints)
  for session in sessions:
   for path_loss in (False,True):
    for rotation in (False,True):
     policy=RoutePolicy('b',frozenset(('de','nl')),frozenset(('ru1','ru2')),path_loss,rotation)
     for force in (False,True):
      for excluded in (None,'ru1','ru2'):
       exits=(Exit('de',score=2),Exit('nl',score=1),Exit('denied',score=-100))
       if session and session.exit_id=='de':exits=(Exit('de',ExitState.DRAINING,2),*exits[1:])
       def exhaustive():
        try:return select_route(policy,exits,actual,now=1,session=session,exclude_proxy_id=excluded,force_rotate=force)
        except RouteUnavailable:
         if not excluded or not any(p.id==excluded for p in actual):raise
         return select_route(policy,exits,actual,now=1,session=session,force_rotate=force)
       checked=[]
       def verify(proxy,exit):checked.append((proxy,exit));return (proxy,exit) in healthy
       try:expected=exhaustive()
       except RouteUnavailable:
        with pytest.raises(RouteUnavailable):verified_route(policy,exits,hints,verify,now=1,session=session,exclude_proxy_id=excluded,force_rotate=force)
       else:assert verified_route(policy,exits,hints,verify,now=1,session=session,exclude_proxy_id=excluded,force_rotate=force)==expected
       assert len(checked)==len(set(checked)) and set(checked)<=set(edges)


def test_admission_checks_selected_native_graph_once_not_twice(postgres_system,monkeypatch):
 system=postgres_system;prepared(system);calls=[];original=RelayDelivery.validate_plan
 def checked(self,c,row,**kw):
  calls.append((row['node_id'],public_plan(row).grant['role']))
  return original(self,c,row,**kw)
 monkeypatch.setattr(RelayDelivery,'validate_plan',checked)
 result=resolve(system)
 assert len(calls)==2 and set(calls)=={(result['proxyId'],'proxy'),('de','exit')}


def test_full_strict_discovery_can_use_a_single_connection_pool(postgres_system,monkeypatch):
 from sqlalchemy import create_engine
 system=postgres_system;prepared(system)
 original=system.store.engine
 engine=create_engine(original.url,pool_size=1,max_overflow=0,pool_timeout=.2)
 for owner in (system.store,system.service.repository,system.service.secrets.repository,system.service.workloads.repository):monkeypatch.setattr(owner,'engine',engine)
 try:assert resolve(system)['exitId']=='de'
 finally:engine.dispose()
