"""Measure the real strict discovery path; no production DB or traffic effects."""
from collections import Counter,defaultdict
from contextlib import contextmanager
import functools,json,os,re,time
from pathlib import Path
import pytest
from sqlalchemy import event
from platform_backend.modules.network.tests.test_receipt_transactions import postgres_system
from platform_backend.modules.network.tests.test_relay_readiness import strict,path_ready,resolve
from platform_backend.modules.network.relay_delivery import RelayDelivery
from platform_backend.modules.network.transport_credentials import TransportCredentials

@pytest.mark.skipif(not os.environ.get('PLATFORM_DISCOVERY_PROFILE_OUT'),reason='Opt-in SQL roundtrip cost model')
@pytest.mark.parametrize('path_count',[1,2])
@pytest.mark.parametrize('rtt',[0,.005])
def test_strict_discovery_query_cost(postgres_system,monkeypatch,tmp_path,path_count,rtt):
 system=postgres_system;data,relay,w,allocations,clock=strict(system)
 for node in ('ru1','ru2')[:path_count]:path_ready(system,data,relay,w,allocations[node,'de'],key='profile-'+node)
 start=time.monotonic();epoch=clock[0];system.service.clock=lambda:epoch+time.monotonic()-start
 phase=['scope'];queries=defaultdict(Counter);calls=defaultdict(Counter);times={};statements=[]
 original=system.service.repository.discovery_transaction;sign=system.service.proxy_signing_key
 @contextmanager
 def scoped(**kw):
  previous=phase[0];phase[0]='final' if kw.get('read_authority') else 'initial';began=time.perf_counter()
  try:
   with original(**kw) as records:yield records
  finally:times[phase[0]]=time.perf_counter()-began;phase[0]=previous
 def signing(*a,**kw):
  previous=phase[0];phase[0]='signing';began=time.perf_counter()
  try:return sign(*a,**kw)
  finally:times['signing']=time.perf_counter()-began;phase[0]=previous
 monkeypatch.setattr(system.service.repository,'discovery_transaction',scoped);monkeypatch.setattr(system.service,'proxy_signing_key',signing)
 def instrument(cls,name):
  original=getattr(cls,name)
  @functools.wraps(original)
  def call(*a,**kw):calls[phase[0]][cls.__name__+'.'+name]+=1;return original(*a,**kw)
  monkeypatch.setattr(cls,name,call)
 for cls,names in ((RelayDelivery,('validate_plan','refreshed_view','_checked_link_context','current_health_until')),(TransportCredentials,('checked_delivery','checked_context','for_node'))):
  for name in names:instrument(cls,name)
 def before(c,cursor,statement,parameters,context,many):
  tables=','.join(sorted(set(re.findall(r'(?:FROM|JOIN|INTO|UPDATE) ([a-z_]+)',statement))))
  tag=tables or ('advisory' if 'pg_advisory' in statement else 'other')
  queries[phase[0]][tag]+=1
  if re.match(r'\s*(INSERT|UPDATE|DELETE)',statement,re.I):statements.append((phase[0],tag))
 def after(*a):
  if rtt:time.sleep(rtt)
 event.listen(system.store.engine,'before_cursor_execute',before);event.listen(system.store.engine,'after_cursor_execute',after)
 began=time.perf_counter()
 try:result=resolve(system)
 finally:event.remove(system.store.engine,'before_cursor_execute',before);event.remove(system.store.engine,'after_cursor_execute',after)
 elapsed=time.perf_counter()-began
 assert result['exitId']=='de' and result['proxyId'] in ('ru1','ru2') and result['validUntil']>system.service.clock()
 out={'pathCount':path_count,'simulatedQueryDelaySeconds':rtt,'seconds':elapsed,'phases':times,'queries':{p:dict(v) for p,v in queries.items()},'queryTotals':{p:sum(v.values()) for p,v in queries.items()},'methodCounts':{p:dict(v) for p,v in calls.items()},'writes':statements,'credentialLogged':False,'nativeEffects':'Exact receipt doubles only; real stored grants, credentials/PKI, paired health, authority and discovery code','remainingAdmissionSeconds':result['validUntil']-system.service.clock()}
 folder=Path(os.environ.get('PLATFORM_DISCOVERY_PROFILE_OUT',tmp_path));folder.mkdir(parents=True,exist_ok=True);(folder/('paths-'+str(path_count)+'-delay-'+str(int(rtt*1000))+'.json')).write_text(json.dumps(out,indent=2)+'\n')
