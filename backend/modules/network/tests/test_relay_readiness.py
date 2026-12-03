"""Discovery joins real encrypted PKI, relay outbox and paired transport evidence.

Native effects use explicit exact-receipt doubles; the separate paired Linux
scenario proves the actual listeners and ICMP path with production discovery.
"""
from copy import deepcopy
import json,time
import pytest
from sqlalchemy import select,update
from platform_backend.common.errors import DomainError
from platform_backend.modules.network.egress_contracts import ResolveRoute
from platform_backend.modules.network.egress_repository import sessions
from platform_backend.modules.network.relay_delivery import RelayDelivery,intents,probes,public_plan
from platform_backend.modules.network.transport_delivery import TransportDelivery
from platform_backend.modules.vps import repository
from .test_transport_credentials import system,broker
from .test_transport_delivery import CONTROL,Native as DataNative,apply_all
from .test_relay_delivery import Native,run
from .test_egress_discovery import ADMIN
from .test_receipt_transactions import postgres_system


def strict(system):
    del system.service.transport_health;del system.service.relay_health
    clock=[time.time()];system.service.clock=lambda:clock[0]
    _,allocations=broker(system)
    data=TransportDelivery(system.store,system.service.secrets,clock=lambda:clock[0],controller_service=system.service)
    relay=RelayDelivery(system.service);w,_=system.identity('ru1','svc-vpn')
    return data,relay,w,allocations,clock


def resolve(system,**values):return system.service.resolve(system.workload,ResolveRoute(bindingId='vpn-ai',**values))
def unavailable(system,**values):
    with pytest.raises(DomainError) as error:resolve(system,**values)
    assert error.value.code=='unavailable'


def data_ready(system,data,a,key):
    issued=data.issue(CONTROL,a['id'],a['incarnation'],0,key);native=DataNative(data)
    apply_all(system,data,issued,native)
    probed=data.probe(CONTROL,issued['id'],key+'-probe');apply_all(system,data,probed,native,True)
    return issued


def relay_ready(system,relay,w,node,role,link,key):
    issued=relay.issue(w,node,role,link,0,key);native=Native(relay)
    run(system,relay,issued,native)
    probed=relay.probe(w,issued['id'],key+'-probe');run(system,relay,probed,native,probe=True)
    return issued,native


def path_ready(system,data,relay,w,a,key='path'):
    data_ready(system,data,a,key+'-data')
    proxy,pnative=relay_ready(system,relay,w,a['gatewayVpsId'],'proxy',None,key+'-proxy')
    exit,enative=relay_ready(system,relay,w,a['exitVpsId'],'exit',a['id'],key+'-exit')
    return proxy,exit,pnative,enative


@pytest.mark.parametrize('state',['unconfirmed','configured-only','expired-proof','failed-proof'])
def test_unusable_proxy_skips_expensive_authority_checks_and_unreachable_exit(system,monkeypatch,state):
    data,relay,w,a,clock=strict(system);allocation=a['ru1','de']
    data_ready(system,data,allocation,'negative-data')
    proxy=relay.issue(w,'ru1','proxy',None,0,'negative-proxy');native=Native(relay)
    if state!='unconfirmed':run(system,relay,proxy,native)
    if state in ('expired-proof','failed-proof'):
        probe=relay.probe(w,proxy['id'],'negative-probe');run(system,relay,probe,native,probe=True)
        if state=='expired-proof':clock[0]+=31
        else:
            with system.store.engine.begin() as c:
                c.execute(update(repository.jobs).where(repository.jobs.c.id==probe['probe']['operationId']).values(status='failed'))
    # Even a proven exit cannot form a route without the proxy. Its full
    # metadata checks must not lengthen this guaranteed-negative decision.
    relay_ready(system,relay,w,'de','exit',allocation['id'],'negative-exit')
    monkeypatch.setattr(RelayDelivery,'validate_plan',lambda *a,**k:pytest.fail('Unusable path loaded full authority graph'))
    monkeypatch.setattr(system.service.secrets,'reveal',lambda *a,**k:pytest.fail('Negative hint revealed a key'))
    with system.service.repository.transaction(read_authority=True) as records:
        assert system.service.relay_health(records)=={}


@pytest.mark.parametrize('change',['expiry','controller','tls','probe-failure'])
def test_positive_preflight_cannot_bypass_later_expiry_or_authority_change(postgres_system,monkeypatch,change):
    # SQLite's BEGIN IMMEDIATE deliberately excludes a second writer here;
    # exercise the actual PostgreSQL interleaving before scope/secret locks.
    system=postgres_system
    data,relay,w,a,clock=strict(system);proxy,_,_,_=path_ready(system,data,relay,w,a['ru1','de'])
    original=RelayDelivery.has_health_candidate;changed=[]
    def hint(self,c,row):
        value=original(self,c,row)
        if value and not changed:
            changed.append(True)
            if change=='expiry':clock[0]+=31
            elif change=='controller':system.workloads.repository.revoke(w['id'])
            elif change=='tls':
                ref=public_plan(row).tls['credentialRef'];secret=self.secrets.get(ADMIN,ref)
                self.secrets.archive(ADMIN,ref,secret.revision)
            else:
                ident=c.scalar(select(probes.c.job_id).where(probes.c.delivery_id==proxy['id']))
                # Job completion may change outside the network authority lock.
                c.execute(update(repository.jobs).where(repository.jobs.c.id==ident).values(status='failed'))
        return value
    monkeypatch.setattr(RelayDelivery,'has_health_candidate',hint)
    with system.service.repository.transaction(read_authority=True) as records:
        assert system.service.relay_health(records)=={}
    assert changed


def test_health_preflight_takes_no_job_locks_but_final_health_keeps_them(postgres_system,monkeypatch):
    from sqlalchemy import event
    system=postgres_system
    data,relay,w,a,clock=strict(system);proxy,_,_,_=path_ready(system,data,relay,w,a['ru1','de'])
    statements=[]
    def captured(c,cursor,statement,parameters,context,many):statements.append(statement)
    event.listen(system.store.engine,'before_cursor_execute',captured)
    try:
        with system.service.repository.transaction(read_authority=True) as records:
            row=relay.row(records.connection,proxy['id']);statements.clear()
            assert relay.has_health_candidate(records.connection,row)
            assert not any('FOR SHARE' in s or 'FOR UPDATE' in s for s in statements)
            statements.clear();assert relay.current_health_until(records.connection,row)>clock[0]
            assert any('FOR SHARE' in s for s in statements)
    finally:event.remove(system.store.engine,'before_cursor_execute',captured)


def test_transport_and_reported_health_never_replace_both_fresh_http_components(system,monkeypatch):
    data,relay,w,a,clock=strict(system);allocation=a['ru1','de']
    data_ready(system,data,allocation,'data');unavailable(system)
    with system.store.engine.connect() as c:assert not c.execute(select(sessions)).first()
    proxy=relay.issue(w,'ru1','proxy',None,0,'proxy');native=Native(relay)
    run(system,relay,proxy,native);unavailable(system)
    probed=relay.probe(w,proxy['id'],'proxy-probe');run(system,relay,probed,native,probe=True);unavailable(system)
    exit=relay.issue(w,'de','exit',allocation['id'],0,'exit');run(system,relay,exit,native);unavailable(system)
    probed=relay.probe(w,exit['id'],'exit-probe');run(system,relay,probed,native,probe=True)
    with system.store.engine.connect() as c:plan=public_plan(relay.row(c,proxy['id']))
    # Discovery may read only the signing key, never either private TLS material.
    original=system.service.secrets.reveal
    def reveal(actor,ident,*args,**kw):
        assert ident==system.config['proxies'][0]['signingSecretRef']
        return original(actor,ident,*args,**kw)
    monkeypatch.setattr(system.service.secrets,'reveal',reveal)
    result=resolve(system)
    assert result['proxyTrust']=={key:plan.tls[key] for key in ('caCertificate','caFingerprint')}
    assert result['validUntil']<=relay.get(w,proxy['id'])['healthyUntil']
    assert result['validUntil']<=relay.get(w,exit['id'])['healthyUntil']
    assert result['exitId']=='de' and 'PRIVATE' not in json.dumps(result)
    import jwt
    claims=jwt.decode(result['credential'],options={'verify_signature':False})
    assert claims['admitUntil']==result['validUntil']<claims['exp']
    clock[0]+=31;unavailable(system)


@pytest.mark.parametrize('change',['proxy-negative','exit-negative','proxy-positive','exit-positive','proxy-agent','exit-pin','controller','tls','signer','source','config'])
def test_latest_current_authority_required_without_historical_proof_fallback(system,change):
    data,relay,w,a,clock=strict(system);allocation=a['ru1','de']
    proxy,exit,_,_=path_ready(system,data,relay,w,allocation);first=resolve(system)
    if change.endswith('-negative'):
        target=proxy if change.startswith('proxy') else exit
        relay.withdraw(w,target['componentId'],1,'deny')
    elif change.endswith('-positive'):
        target=proxy if change.startswith('proxy') else exit
        relay.issue(w,target['nodeId'],'proxy' if change.startswith('proxy') else 'exit',None if change.startswith('proxy') else allocation['id'],1,'new-pending')
    elif change=='proxy-agent':repository.update_agent(system.store,'ru1',desired_status='revoked')
    elif change=='exit-pin':
        host=system.store.host('de');public=json.loads(host['public']);public['hostKeyFingerprint']='SHA256:changed'
        system.store.save_host('de',public=json.dumps(public))
    elif change=='controller':system.workloads.repository.revoke(w['id'])
    elif change in ('tls','signer'):
        with system.store.engine.connect() as c:plan=public_plan(relay.row(c,proxy['id']))
        ref=plan.tls['credentialRef'] if change=='tls' else system.config['proxies'][0]['signingSecretRef']
        secret=relay.secrets.get(ADMIN,ref);relay.secrets.archive(ADMIN,ref,secret.revision)
    elif change=='source':system.store.save_host('source',status='detached')
    else:
        config=deepcopy(system.config);config['bindings'][0]['leaseSeconds']=60
        system.service.configure(ADMIN,config,1,'changed')
    if change=='source':
        with pytest.raises(DomainError) as error:resolve(system,routeSessionId=first['routeSessionId'])
        assert error.value.code=='forbidden'
    else:unavailable(system,routeSessionId=first['routeSessionId'])


@pytest.mark.parametrize('outcome',['pending','failed','cancelled','outcome-unknown','succeeded-without-ack','bad-ack'])
def test_periodic_probe_grace_is_bounded_and_only_for_inflight_work(system,outcome):
    data,relay,w,a,clock=strict(system);proxy,exit,native,_=path_ready(system,data,relay,w,a['ru1','de'])
    first=resolve(system);old=relay.get(w,proxy['id'])['healthyUntil'];clock[0]+=5
    latest=relay.probe(w,proxy['id'],'periodic');assert latest['probe']['pending']
    ident=latest['probe']['operationId']
    if outcome!='pending':
        with system.store.engine.begin() as c:
            if outcome=='bad-ack':
                bad={**public_plan(relay.row(c,proxy['id'])).grant,'status':'http-ready','protocol':'wrong','checkedAt':clock[0]}
                c.execute(update(probes).where(probes.c.id==latest['probe']['id']).values(ack=json.dumps({'receipt':bad})))
            else:c.execute(update(repository.jobs).where(repository.jobs.c.id==ident).values(status='succeeded' if outcome=='succeeded-without-ack' else outcome))
        unavailable(system);assert relay.get(w,proxy['id'])['healthyUntil'] is None
    else:
        assert resolve(system,routeSessionId=first['routeSessionId'])['validUntil']<=old
        assert relay.get(w,proxy['id'])['healthyUntil']==old
        run(system,relay,latest,native,probe=True)
        assert not relay.get(w,proxy['id'])['probe']['pending']
        assert relay.get(w,proxy['id'])['healthyUntil']>old
        # Only this proxy was refreshed; the other component and transport expire.
        clock[0]+=26;unavailable(system)


def test_unknown_target_policy_cannot_disable_http_component_proof(system):
    data,relay,w,a,clock=strict(system)
    config=deepcopy(system.config);config['destinations'][0]['allowUnknownHealth']=True
    system.service.configure(ADMIN,config,1,'unknown-target')
    observations=system.observations(2)
    for value in observations:value['revision']=2;value['readyTargets']=[]
    system.service.report(observations,actor=ADMIN)
    data_ready(system,data,a['ru1','de'],'data');unavailable(system)
    relay_ready(system,relay,w,'ru1','proxy',None,'proxy')
    relay_ready(system,relay,w,'de','exit',a['ru1','de']['id'],'exit')
    assert resolve(system)['exitId']=='de'


def test_another_proven_proxy_preserves_exit_but_unproven_one_cannot_replace_it(system):
    data,relay,w,a,clock=strict(system)
    path_ready(system,data,relay,w,a['ru1','de']);first=resolve(system)
    data_ready(system,data,a['ru2','de'],'second-data')
    assert resolve(system,routeSessionId=first['routeSessionId'],excludeProxyId='ru1')['proxyId']=='ru1'
    proxy,_=relay_ready(system,relay,w,'ru2','proxy',None,'second-proxy')
    assert resolve(system,routeSessionId=first['routeSessionId'],excludeProxyId='ru1')['proxyId']=='ru1'
    relay_ready(system,relay,w,'de','exit',a['ru2','de']['id'],'second-exit')
    result=resolve(system,routeSessionId=first['routeSessionId'],excludeProxyId='ru1')
    assert (result['proxyId'],result['exitId'],result['routeSessionId'])==('ru2','de',first['routeSessionId'])


@pytest.mark.parametrize('change',['withdraw','controller','probe-failure','tls'])
def test_signing_gap_rechecks_relay_authority_before_emitting_any_token(system,monkeypatch,change):
    data,relay,w,a,clock=strict(system);proxy,exit,_,_=path_ready(system,data,relay,w,a['ru1','de'])
    original=system.service.proxy_signing_key;signed=[]
    def read(*args):
        result=original(*args)
        if change=='withdraw':relay.withdraw(w,proxy['componentId'],1,'late-deny')
        elif change=='controller':system.workloads.repository.revoke(w['id'])
        elif change=='probe-failure':
            latest=relay.probe(w,proxy['id'],'late-probe')
            with system.store.engine.begin() as c:c.execute(update(repository.jobs).where(repository.jobs.c.id==latest['probe']['operationId']).values(status='failed'))
        else:
            with system.store.engine.connect() as c:plan=public_plan(relay.row(c,proxy['id']))
            secret=relay.secrets.get(ADMIN,plan.tls['credentialRef']);relay.secrets.archive(ADMIN,secret.id,secret.revision)
        return result
    monkeypatch.setattr(system.service,'proxy_signing_key',read)
    monkeypatch.setattr('platform_backend.modules.network.egress_service.jwt.encode',lambda *a,**k:signed.append(True))
    unavailable(system);assert signed==[]


@pytest.mark.skipif(not __import__('os').environ.get('PLATFORM_TEST_POSTGRES_URL'),reason='Set PLATFORM_TEST_POSTGRES_URL')
@pytest.mark.parametrize('change',['withdraw','probe-failure'])
def test_postgres_final_signing_serializes_with_relay_denial_and_probe_failure(tmp_path,monkeypatch,change):
    import importlib,os,threading
    from uuid import uuid4
    from concurrent.futures import ThreadPoolExecutor,TimeoutError
    from sqlalchemy import create_engine
    from platform_backend.modules.vps.repository import Store
    module=importlib.import_module('platform_backend.modules.network.tests.test_egress_discovery')
    admin=create_engine(os.environ['PLATFORM_TEST_POSTGRES_URL']);schema='relay_admission_'+uuid4().hex
    with admin.begin() as c:c.exec_driver_sql('CREATE SCHEMA '+schema)
    url=admin.url.update_query_dict({'options':'-csearch_path='+schema})
    monkeypatch.setattr(module,'Store',lambda _url,key,state_dir:Store(url,key,state_dir))
    fixture=module.system.__wrapped__(tmp_path);release=threading.Event()
    try:
        system=next(fixture);data,relay,w,a,clock=strict(system)
        proxy,exit,_,_=path_ready(system,data,relay,w,a['ru1','de'])
        with system.store.engine.connect() as c:probe_job=c.scalar(select(probes.c.job_id).where(probes.c.delivery_id==proxy['id']))
        entered=threading.Event();changing=threading.Event()
        import jwt
        original=jwt.encode
        def signing(*args,**kwargs):
            if threading.current_thread().name.startswith('route-final'):
                entered.set();assert release.wait(5)
            return original(*args,**kwargs)
        monkeypatch.setattr('platform_backend.modules.network.egress_service.jwt.encode',signing)
        def deny():
            changing.set()
            if change=='withdraw':return relay.withdraw(w,proxy['componentId'],1,'parallel-deny')
            with system.store.engine.begin() as c:c.execute(update(repository.jobs).where(repository.jobs.c.id==probe_job).values(status='failed'))
        with ThreadPoolExecutor(max_workers=1,thread_name_prefix='route-final') as signer,ThreadPoolExecutor(max_workers=1) as other:
            route=signer.submit(resolve,system);assert entered.wait(5)
            negative=other.submit(deny);assert changing.wait(5)
            try:
                with pytest.raises(TimeoutError):negative.result(.2)
            finally:release.set()
            assert route.result(5)['exitId']=='de';negative.result(5)
        unavailable(system)
    finally:
        release.set();fixture.close()
        with admin.begin() as c:c.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()


def test_components_from_different_controller_instances_cannot_be_joined_into_a_route(system):
    data,relay,w,a,clock=strict(system);allocation=a['ru1','de']
    path_ready(system,data,relay,w,allocation);assert resolve(system)['exitId']=='de'
    successor,_=system.identity('ru1','svc-vpn')
    native=Native(relay)
    exit=relay.issue(successor,'de','exit',allocation['id'],1,'successor-exit');run(system,relay,exit,native)
    probed=relay.probe(successor,exit['id'],'successor-exit-probe');run(system,relay,probed,native,probe=True)
    unavailable(system)
    proxy=relay.issue(successor,'ru1','proxy',None,1,'successor-proxy');run(system,relay,proxy,native)
    probed=relay.probe(successor,proxy['id'],'successor-proxy-probe');run(system,relay,probed,native,probe=True)
    assert resolve(system)['exitId']=='de'
