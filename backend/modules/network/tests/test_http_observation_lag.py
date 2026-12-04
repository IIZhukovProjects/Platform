"""Publication lag cannot veto a newly proven path or revive a negative one."""
from copy import deepcopy
import json
import pytest
from sqlalchemy import select,update,delete
from platform_backend.common.errors import DomainError
from platform_backend.modules.network.egress_repository import Records
from platform_backend.modules.network.relay_delivery import probes
from platform_backend.modules.vps import repository
from .test_transport_credentials import system
from .test_probe_acceptance import probe_backend
from .test_relay_readiness import strict,data_ready,relay_ready,resolve,unavailable
from .test_relay_delivery import Native,run
from .test_egress_discovery import ADMIN


class OriginNative(Native):
    def factory(self,node):
        delegate=super().factory(node);parent=self
        class Client:
            def request(self,method,path,body=None):
                value=delegate.request(method,path,body)
                if method=='POST' and json.loads(body['payload'])['operation']=='inspect':
                    now=parent.service.clock()
                    value['result']['originHealth']={'protocol':'tls-origin-v1','issuedAt':now,'validUntil':now+30,
                        'families':['ipv4'],'targets':getattr(parent,'targets',{'ai':['ipv4']})}
                return value
            def close(self):delegate.close()
        return Client()


def prepared(system,origin=True):
    config=deepcopy(system.config);config['destinations'][0]['healthChecks']=[{'host':'api.example.com'}]
    system.service.configure(ADMIN,config,1,'origin-policy')
    data,relay,w,allocations,clock=strict(system);a=allocations['ru1','de']
    pair=data_ready(system,data,a,'data')
    proxy,pnative=relay_ready(system,relay,w,'ru1','proxy',None,'proxy')
    exit=relay.issue(w,'de','exit',a['id'],0,'exit');enative=OriginNative(relay) if origin else Native(relay)
    run(system,relay,exit,enative);probe=relay.probe(w,exit['id'],'origin');run(system,relay,probe,enative,probe=True)
    publish(system,clock,2)
    clock[0]+=6
    return data,relay,w,clock,pair,proxy,exit,pnative,enative


def publish(system,clock,sequence,change=None):
    rows=system.observations(sequence)
    for row in rows:
        row.update(revision=2,validUntil=clock[0]+5)
        if row['vpsId'] in ('de','nl'):row.update(targetFamilies={'ai':['ipv4']},originValidUntil=clock[0]+5)
    if change:change(rows)
    system.service.report(rows,actor=ADMIN)


def test_fresh_native_path_can_bridge_expired_positive_publication_without_rewriting_it(system):
    _,relay,w,clock,_,proxy,exit,_,_=prepared(system)
    with system.service.repository.transaction(read_authority=True) as records:before=records.nodes()
    result=resolve(system)
    assert result['proxyId']=='ru1' and result['exitId']=='de' and clock[0]<result['validUntil']<=clock[0]+24
    assert result['validUntil']<=min(relay.get(w,proxy['id'])['healthyUntil'],relay.get(w,exit['id'])['healthyUntil'])
    with system.service.repository.transaction(read_authority=True) as records:assert records.nodes()==before


@pytest.mark.parametrize('fault',['negative-proxy','negative-exit','down','target','family','generation','revision','missing-origin','failed-probe','new-intent','controller'])
def test_publication_bridge_never_overrides_negative_or_changed_authority(system,fault):
    data,relay,w,clock,pair,proxy,exit,pnative,enative=prepared(system,origin=fault!='missing-origin')
    if fault in ('failed-probe','new-intent','controller'):
        if fault=='failed-probe':
            with system.store.engine.begin() as c:
                job=c.scalar(select(probes.c.job_id).where(probes.c.delivery_id==exit['id']))
                c.execute(update(repository.jobs).where(repository.jobs.c.id==job).values(status='failed'))
        elif fault=='new-intent':
            with system.store.engine.connect() as c:
                link=next(a['id'] for a in Records(c).allocations() if a['gatewayVpsId']=='ru1' and a['exitVpsId']=='de')
            relay.issue(w,'de','exit',link,1,'newer')
        else:system.workloads.repository.revoke(w['id'])
    elif fault!='missing-origin':
        with system.service.repository.transaction() as records:
            for row in records.nodes():
                if row['vpsId'] not in ('ru1','de'):continue
                if fault=='negative-proxy' and row['vpsId']=='ru1':row['ready']=False
                if fault=='negative-exit' and row['vpsId']=='de':row['ready']=False
                if fault=='down':row['state']='down'
                if fault=='target' and row['vpsId']=='de':row['readyTargets']=[]
                if fault=='family' and row['vpsId']=='de':row['targetFamilies']={'ai':[]}
                if fault=='generation':row['generation']=2
                if fault=='revision':row['revision']=1
                records.save_node(row)
    unavailable(system)


def test_current_negative_origin_proof_blocks_a_previous_positive_publication(system):
    _,relay,w,_,_,_,exit,_,native=prepared(system)
    native.targets={}
    value=relay.probe(w,exit['id'],'target-unavailable');run(system,relay,value,native,probe=True)
    unavailable(system)


def test_late_negative_report_during_signing_key_read_cannot_issue_token(system,monkeypatch):
    _,_,_,clock,*_=prepared(system);original=system.service.proxy_signing_key;signed=[]
    # Inject after the atomic key-read commit, before final route validation.
    def reveal(*args,**kwargs):
        value=original(*args,**kwargs)
        publish(system,clock,3,lambda rows:next(r for r in rows if r['vpsId']=='ru1').update(ready=False,state='down'))
        return value
    monkeypatch.setattr(system.service,'proxy_signing_key',reveal)
    monkeypatch.setattr('platform_backend.modules.network.egress_service.jwt.encode',lambda *a,**k:signed.append(True))
    unavailable(system);assert not signed


def test_bridge_has_bounded_publication_lag_even_when_all_native_proofs_are_renewed(system):
    from .test_transport_delivery import Native as DataNative,apply_all,CONTROL
    data,relay,w,clock,pair,proxy,exit,pnative,enative=prepared(system)
    clock[0]+=31
    value=data.probe(CONTROL,pair['id'],'renewed-data');apply_all(system,data,value,DataNative(data),True)
    for component,native in ((proxy,pnative),(exit,enative)):
        value=relay.probe(w,component['id'],'renewed-'+component['id']);run(system,relay,value,native,probe=True)
    with system.service.repository.transaction(read_authority=True) as records:
        assert system.service.transport_health(records)['ru1','de']>clock[0]
        assert system.service.relay_health(records)['ru1','de'].until>clock[0]
    unavailable(system)


def test_new_negative_origin_also_vetoes_a_still_fresh_published_positive(system):
    _,relay,w,clock,_,_,exit,_,native=prepared(system)
    publish(system,clock,3)
    native.targets={}
    value=relay.probe(w,exit['id'],'fresh-negative-origin');run(system,relay,value,native,probe=True)
    unavailable(system)


@pytest.mark.parametrize('status',['needs_attention','failed','cancelled','outcome-unknown','unrecognized-terminal'])
def test_new_unconfirmed_transport_outcome_never_reuses_previous_health(system,status):
    from .test_transport_delivery import CONTROL
    data,_,_,_,pair,*_=prepared(system)
    value=data.probe(CONTROL,pair['id'],'unknown-new-probe',accepted_only=True)
    with system.store.engine.begin() as c:
        c.execute(update(repository.jobs).where(repository.jobs.c.id==value['operations'][0]['operationId']).values(status=status))
    unavailable(system)


def test_absent_published_proxy_is_not_recreated_from_native_receipts(system):
    from platform_backend.modules.network.egress_repository import observations
    prepared(system)
    with system.store.engine.begin() as c:c.execute(delete(observations).where(observations.c.id=='ru1'))
    unavailable(system)
