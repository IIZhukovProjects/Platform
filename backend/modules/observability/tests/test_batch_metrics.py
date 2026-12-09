from types import SimpleNamespace
import time
import pytest
from sqlalchemy import create_engine,insert
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps.repository import host_projects
from platform_backend.modules.observability import host_metrics


def service(monkeypatch,zone_for=None):
    engine=create_engine('sqlite://');host_projects.create(engine)
    with engine.begin() as c:c.execute(insert(host_projects),[{'host_id':'vps_a','project_id':'a'},{'host_id':'vps_b','project_id':'b'}])
    calls=[]
    def query(zone,scope,route,params):
        calls.append((zone,scope,route,params));return {'status':'success','data':{'result':[
            {'metric':{'platform_vps_id':h,'platform_metric':'cpu_usage_ratio'},'value':[time.time(),'.2']}
            for h in ('vps_a','vps_b','vps_foreign')]}}
    s=object.__new__(host_metrics.HostMetrics)
    s.store=SimpleNamespace(engine=engine,list_hosts=lambda:[{'id':'vps_a'},{'id':'vps_b'}])
    s.collectors=SimpleNamespace(many=lambda ids:{h:{'zone_id':(zone_for or {}).get(h,'zone'),'enabled':True} for h in ids})
    s.zones=SimpleNamespace(list=lambda:[])
    s.queries=SimpleNamespace(query_zone=query)
    monkeypatch.setattr(host_metrics,'MonitoringRepository',lambda _:SimpleNamespace(list=lambda:[]))
    return s,calls


def test_one_query_for_same_zone_and_no_foreign_series(monkeypatch):
    s,calls=service(monkeypatch)
    series,errors=s.latest_many(Principal('admin',True),['vps_a','vps_b','vps_a'])
    assert errors=={} and len(calls)==1 and len(series)==6
    assert {v.target.id for v in series}=={'vps_a','vps_b'}
    assert all(v.points for v in series if v.metric=='cpu_usage_ratio')
    assert 'avg by (platform_vps_id)' in calls[0][3]['query']


def test_batch_authorizes_each_vps_and_never_queries_denied_scope(monkeypatch):
    s,calls=service(monkeypatch)
    actor=Principal('viewer',False,(('project','a',('vps.read','vps.metrics.read')),))
    series,errors=s.latest_many(actor,['vps_a','vps_b','missing'])
    assert errors['vps_b']['code']=='FORBIDDEN' and errors['missing']['code']=='NOT_FOUND'
    assert {v.target.id for v in series}=={'vps_a'}
    assert 'vps_b' not in calls[0][3]['query']
    s.latest_many(Principal('nobody',False),['vps_a'])
    assert len(calls)==1


def test_batch_separates_zones_and_bounds_input(monkeypatch):
    s,calls=service(monkeypatch,{'vps_b':'other_zone'})
    series,_=s.latest_many(Principal('admin',True),['vps_a','vps_b'])
    assert len(calls)==2
    for ids in ([],['x'+str(i) for i in range(101)],['vps_a"} or up{']):
        with pytest.raises(DomainError):s.latest_many(Principal('admin',True),ids)
    assert len(calls)==2
