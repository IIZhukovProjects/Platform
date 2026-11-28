"""Profile configuration prerequisites require current full ACKs and paired proof."""
import json,time
import pytest
from sqlalchemy import select,update
from platform_backend.modules.network.tests.test_egress_discovery import system,ADMIN
from platform_backend.modules.network.tests.test_wg_forward_delivery import setup,issue,run,Native
from platform_backend.modules.network.wg_forward_delivery import intents
from platform_backend.modules.network.transport_delivery import TransportDelivery,batches
from platform_backend.modules.network.tests.test_transport_delivery import CONTROL,Native as DataNative,apply_all
from platform_backend.modules.network.egress_contracts import ApplicationConfiguration
from platform_backend.modules.vps import repository


def prepared(system,*,complete=True):
    service,w,token,body,policy,a=setup(system)
    del system.service.transport_health
    replica,_=system.identity('source','svc-vpn')
    assert system.service.application_configuration(replica)['wgForwarding']==[]
    data=TransportDelivery(system.store,system.service.secrets,controller_service=system.service)
    with system.store.engine.connect() as c:batch=c.execute(select(batches).where(batches.c.operation=='configure')).mappings().one()
    probe=data.probe(CONTROL,batch['id'],'wg-prerequisites')
    native_data=DataNative(data);apply_all(system,data,probe,native_data,probe=True)
    native=Native(complete=complete)
    entry=issue(service,w,policy);run(system,service,entry,native)
    assert system.service.application_configuration(replica)['wgForwarding']==[]
    foreign=issue(service,w,policy,node='de',key='de');run(system,service,foreign,native)
    return service,w,replica,body,policy,entry,foreign,data,probe


def test_current_prerequisites_are_public_replica_readable_and_bounded_by_both_grants_and_probe(system,monkeypatch):
    service,w,replica,body,policy,entry,foreign,data,probe=prepared(system)
    monkeypatch.setattr(service.service.secrets,'reveal',lambda *a,**k:pytest.fail('Profile readiness read a private key'))
    raw=system.service.application_configuration(replica);ApplicationConfiguration.model_validate(raw)
    [proof]=raw['wgForwarding']
    assert proof['ingressId']=='ru1' and proof['selections']==body.selections
    assert proof['catalogHash']==body.catalog.policyHash and proof['catalogRevision']==body.catalog.revision
    assert time.time()<proof['readyUntilByExit']['de']<=min(entry['expiresAt'],foreign['expiresAt'],data.get(CONTROL,probe['id'])['healthyUntil'])
    assert set(proof)=={'ingressId','catalogRevision','catalogHash','selections','readyUntilByExit'}
    assert system.key not in json.dumps(raw) and 'grantDigest' not in json.dumps(proof)
    from fastapi.testclient import TestClient
    from platform_backend.app import create_app
    app=create_app(system.store,'operator-not-app');app.state.internet_egress.catalog=system.service.catalog
    _,token=system.identity('source','svc-vpn')
    with TestClient(app) as http:
        response=http.get('/api/v1/network/internet/application/configuration',headers={'Authorization':token})
        assert response.status_code==200 and response.headers['Cache-Control']=='no-store'
        assert response.json()['wgForwarding'][0]['selections']==body.selections
        assert http.get('/api/v1/network/internet/application/configuration',headers={'Authorization':system.authorization}).status_code==403


@pytest.mark.parametrize('change',['new-entry','new-exit','deny-entry','deny-exit','policy','controller','pin','data-deny','probe-expired','partial-families','bad-ack'])
def test_stale_or_incomplete_evidence_never_falls_back_to_old_ready_profile(system,change):
    service,w,replica,body,policy,entry,foreign,data,probe=prepared(system,complete=change!='partial-families')
    if change in ('new-entry','new-exit'):issue(service,w,policy,node='ru1' if change=='new-entry' else 'de',expected=1,key=change)
    elif change in ('deny-entry','deny-exit'):service.withdraw(w,'ru1' if change=='deny-entry' else 'de',1,change,2,1)
    elif change=='policy':service.publish(w,body.catalog,{'ru1':{}},1,'new',2,1)
    elif change=='controller':system.workloads.repository.revoke(w['id'])
    elif change=='pin':
        host=system.store.host('de');public=json.loads(host['public']);public['hostKeyFingerprint']='SHA256:changed';system.store.save_host('de',public=json.dumps(public))
    elif change=='data-deny':data.issue(CONTROL,probe['linkId'],1,1,'deny',operation='withdraw')
    elif change=='probe-expired':system.service.clock=lambda:time.time()+31
    elif change=='bad-ack':
        with system.store.engine.begin() as c:
            ack=json.loads(c.scalar(select(intents.c.ack).where(intents.c.id==entry['id'])));ack['receipt']['installedTuples']=True
            c.execute(update(intents).where(intents.c.id==entry['id']).values(ack=json.dumps(ack)))
    assert system.service.application_configuration(replica)['wgForwarding']==[]



def test_one_ingress_withdrawal_keeps_other_ingress_through_shared_exit_configured(system):
    from copy import deepcopy
    from platform_backend.modules.network.tests.test_node_operations import request as peer_request
    from platform_backend.modules.network.tests.test_transport_credentials import broker
    from platform_backend.modules.network.wg_forward_delivery import WGForwardDelivery
    body=peer_request(system)
    config=deepcopy(system.node_config);second={**config['ingresses'][0],'vpsId':'ru2','endpoint':'second.example.test:51875'}
    config['ingresses'].append(second)
    next(g for g in config['topology']['gateways'] if g['vpsId']=='ru2')['roles'].append('ingress')
    host=system.store.host('ru2');public=json.loads(host['public']);public['labels']['vpn.ingress']='true';system.store.save_host('ru2',public=json.dumps(public))
    system.service.configure(ADMIN,config,2,'second-ingress')
    _,allocations=broker(system);data=TransportDelivery(system.store,system.service.secrets,controller_service=system.service)
    native_data=DataNative(data)
    for node in ('ru1','ru2'):
        value=data.issue(CONTROL,allocations[node,'de']['id'],1,0,'data-'+node)
        apply_all(system,data,value,native_data)
        probe=data.probe(CONTROL,value['id'],'proof-'+node);apply_all(system,data,probe,native_data,probe=True)
    del system.service.transport_health
    w,_=system.identity('ru1','svc-vpn');replica,_=system.identity('source','svc-vpn');service=WGForwardDelivery(system.service)
    policy=service.publish(w,body.catalog,{'ru1':body.selections,'ru2':body.selections},0,'two-ingresses',3,1)
    native=Native(complete=True)
    for node in ('ru1','ru2','de'):
        value=service.issue(w,node,policy['id'],0,node,3,1);run(system,service,value,native)
    assert {p['ingressId'] for p in system.service.application_configuration(replica)['wgForwarding']}=={'ru1','ru2'}
    negative=service.withdraw(w,'ru1',1,'only-one-ingress',3,1);run(system,service,negative,native)
    [remaining]=system.service.application_configuration(replica)['wgForwarding']
    assert remaining['ingressId']=='ru2' and remaining['selections']==body.selections
