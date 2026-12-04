"""Real discovery evidence projection; no injected ready-links provider here."""
from copy import deepcopy
import json,time
import pytest
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.modules.network.egress_contracts import ResolveRoute,InternetConfiguration
from platform_backend.modules.network.transport_delivery import TransportDelivery
from platform_backend.modules.network.egress_repository import sessions
from platform_backend.modules.vps import repository
from .test_transport_credentials import system,broker
from .test_transport_delivery import Native,apply_all,jobs,CONTROL
from .test_egress_discovery import ADMIN


def strict(system):
    del system.service.transport_health  # remove explicit policy-unit dependency stub
    clock=[time.time()];system.service.clock=lambda:clock[0]
    _,allocations=broker(system)
    delivery=TransportDelivery(system.store,system.service.secrets,clock=lambda:clock[0])
    return delivery,allocations,clock


def resolve(system,**values):
    return system.service.resolve(system.workload,ResolveRoute(bindingId='vpn-ai',**values))


def healthy(system,delivery,a,key='one'):
    issued=delivery.issue(CONTROL,a['id'],1,0,key);native=Native(delivery)
    apply_all(system,delivery,issued,native)
    probe=delivery.probe(CONTROL,issued['id'],'health-'+key);apply_all(system,delivery,probe,native,True)
    return issued,probe,native


def unavailable(system,**values):
    with pytest.raises(DomainError) as error:resolve(system,**values)
    assert error.value.code=='unavailable'


def test_reported_ready_and_even_two_configure_acks_cannot_replace_both_actual_probe_receipts(system):
    delivery,a,clock=strict(system);allocation=a['ru1','de']
    unavailable(system)
    with system.store.engine.connect() as connection:assert not connection.execute(select(sessions)).first()
    issued=delivery.issue(CONTROL,allocation['id'],1,0,'one');native=Native(delivery)
    apply_all(system,delivery,issued,native);unavailable(system)
    probe=delivery.probe(CONTROL,issued['id'],'health')
    from platform_vps_worker.transport import dispatch_transport
    dispatch_transport(system.store,jobs(system,probe,True)[0],service=delivery,client_factory=native.factory)
    unavailable(system)
    dispatch_transport(system.store,jobs(system,probe,True)[1],service=delivery,client_factory=native.factory)
    result=resolve(system)
    deadline=delivery.get(CONTROL,issued['id'])['healthyUntil']
    assert result['proxyId']=='ru1' and result['exitId']=='de' and result['validUntil']<=deadline<=clock[0]+30
    import jwt
    claims=jwt.decode(result['credential'],options={'verify_signature':False})
    assert claims['admitUntil']==result['validUntil'] and claims['exp']>claims['admitUntil']
    assert claims['exp']<=clock[0]+900
    clock[0]+=31;unavailable(system)


@pytest.mark.parametrize('change',['negative','unbatched-new-intent','secret','agent','pin','observation','target'])
def test_health_never_falls_back_to_old_proof_after_authority_or_observation_change(system,change):
    delivery,a,clock=strict(system);allocation=a['ru1','de']
    issued,probe,native=healthy(system,delivery,allocation)
    first=resolve(system)
    if change=='negative':delivery.issue(CONTROL,allocation['id'],1,1,'deny',operation='withdraw')
    elif change=='unbatched-new-intent':
        # A newer intent exported outside paired delivery has no accepted probes.
        delivery.credentials.issue(CONTROL,allocation['id'],1,expected_sequence=1,idempotency_key='ssh-only')
    elif change=='secret':
        from platform_backend.modules.network.transport_credentials import link_credentials
        with system.store.engine.connect() as connection:reference=connection.scalar(select(link_credentials.c.carrier_id))
        secret=delivery.secrets.get(CONTROL,reference);delivery.secrets.archive(CONTROL,reference,secret.revision)
    elif change=='agent':repository.update_agent(system.store,'de',desired_status='revoked')
    elif change=='pin':
        host=system.store.host('de');value=json.loads(host['public']);value['hostKeyFingerprint']='SHA256:changed'
        system.store.save_host('de',public=json.dumps(value))
    else:
        observations=system.observations(2)
        exit=next(value for value in observations if value['vpsId']=='de')
        if change=='observation':exit.update(ready=False,state='down')
        else:exit['readyTargets']=[]
        system.service.report(observations,actor=ADMIN)
    unavailable(system,routeSessionId=first['routeSessionId'])


def test_unknown_destination_health_policy_cannot_disable_transport_proof(system):
    delivery,a,clock=strict(system)
    raw=deepcopy(system.config);raw['destinations'][0]['allowUnknownHealth']=True
    system.service.configure(ADMIN,raw,1,'unknown-health')
    observations=system.observations(2)
    for item in observations:item['revision']=2;item['readyTargets']=[]
    system.service.report(observations,actor=ADMIN)
    unavailable(system)
    issued,_,_=healthy(system,delivery,a['ru1','de'])
    assert resolve(system)['exitId']=='de'


def test_proxy_replacement_requires_own_paired_proof_and_preserves_foreign_exit(system):
    delivery,a,clock=strict(system)
    healthy(system,delivery,a['ru1','de']);first=resolve(system)
    # Exclusion hint can retry the only proven path; it cannot invent RU2 health.
    assert resolve(system,routeSessionId=first['routeSessionId'],excludeProxyId='ru1')['proxyId']=='ru1'
    healthy(system,delivery,a['ru2','de'],'second')
    second=resolve(system,routeSessionId=first['routeSessionId'],excludeProxyId='ru1')
    assert second['proxyId']=='ru2' and second['exitId']==first['exitId'] and second['routeSessionId']==first['routeSessionId']


@pytest.mark.parametrize('late_change',['expire','report','withdraw'])
def test_secret_read_gap_is_rechecked_before_any_token_is_signed(system,monkeypatch,late_change):
    delivery,a,clock=strict(system);allocation=a['ru1','de']
    healthy(system,delivery,allocation)
    original=system.service.proxy_signing_key
    signed=[]
    # Inject after the atomic key-read commit, before final route validation.
    def reveal(*args,**kw):
        value=original(*args,**kw)
        if late_change=='expire':clock[0]+=31
        elif late_change=='withdraw':delivery.issue(CONTROL,allocation['id'],1,1,'late-deny',operation='withdraw')
        else:
            observations=system.observations(2)
            next(item for item in observations if item['vpsId']=='ru1').update(ready=False,state='down')
            system.service.report(observations,actor=ADMIN)
        return value
    monkeypatch.setattr(system.service,'proxy_signing_key',reveal)
    monkeypatch.setattr('platform_backend.modules.network.egress_service.jwt.encode',lambda *args,**kw:signed.append(True))
    unavailable(system);assert signed==[]


def test_lost_path_does_not_rotate_pinned_foreign_exit_when_another_exit_is_healthy(system):
    delivery,a,clock=strict(system)
    issued,_,_=healthy(system,delivery,a['ru1','de'])
    healthy(system,delivery,a['ru1','nl'],'other-exit')
    first=resolve(system)
    assert first['exitId']=='de'
    delivery.issue(CONTROL,a['ru1','de']['id'],1,1,'deny-de',operation='withdraw')
    unavailable(system,routeSessionId=first['routeSessionId'])
    assert resolve(system,affinityKey='new-logical-session')['exitId']=='nl'
