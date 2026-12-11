import base64,json,time
from types import SimpleNamespace
import pytest
from sqlalchemy import insert,update,select
from agent.tests.test_host_metrics import sampler
from platform_backend.modules.vps.tests.support import store
from platform_backend.modules.vps.repository import ensure_agent,hosts
from platform_backend.modules.vps.state_repository import agents
from platform_backend.modules.vps.control_routes import pools
from platform_backend.modules.observability.host_relay_repository import HostRelayRepository,relays
from platform_backend.modules.observability.host_samples import host_payload
from platform_backend.modules.observability.repository import CollectorRepository,MonitoringRepository
from platform_backend.modules.observability.tests.test_monitoring import zone
from platform_vps_worker.host_metrics import HostMetricsRelay


def configured(store):
    ident=zone(store);MonitoringRepository(store).save(ident,'vps_one',None,0,'123:test-token','123')
    ensure_agent(store,'vps_one')
    with store.engine.begin() as c:
        c.execute(update(agents).values(remote_identity='agent_'+'a'*32,status='ready'))
        c.execute(insert(pools).values(target='vps_one',revision=1))
    return ident,HostRelayRepository(store)


def sample(monkeypatch):
    value=sampler(monkeypatch,time.time()).snapshot()
    value['_transport']={'mode':'icmp-control','gatewayVpsId':'vps_gateway'}
    return value


def test_sample_rejects_direct_stale_wrong_identity_and_unbounded_payload(monkeypatch):
    s=sample(monkeypatch);host={'id':'vps_one','name':'one'}
    raw=host_payload(s,host,s['identity'],time.time())
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    request=ExportMetricsServiceRequest.FromString(raw)
    resource=request.resource_metrics[0]
    attrs={a.key:a.value.string_value for a in resource.resource.attributes}
    assert attrs['platform.vps.id']=='vps_one'
    assert all(any(a.key=='platform_collection_transport' and a.value.string_value=='icmp' for a in p.attributes)
               for m in resource.scope_metrics[0].metrics for p in getattr(m,m.WhichOneof('data')).data_points)
    for change in ({'identity':'wrong'}, {'observedAt':0},{'_transport':{'mode':'wireguard'}}, {'payload':'x'*400000}):
        with pytest.raises(ValueError):host_payload({**s,**change},host,s['identity'],time.time())


def test_claim_is_fenced_and_revocation_cannot_publish(store):
    ident,repo=configured(store);lease=repo.claim();assert lease and repo.claim() is None
    repo.check(lease)
    with store.engine.begin() as c:c.execute(update(agents).values(desired_status='revoked'))
    with pytest.raises(ValueError):repo.check(lease)
    assert not repo.finish({**lease,'token':'wrong'},observed=time.time())
    assert repo.finish(lease,error='Revoked')
    assert not repo.status('vps_one')['active']


def test_handoff_only_after_acceptance_once_and_without_poll_operations(store):
    ident,repo=configured(store);CollectorRepository(store).ensure_enabled(ident,'vps_one')
    # The fixture has a built-in zone site, so use the relay state itself here.
    before=len(store.list_jobs());lease=repo.claim()
    assert repo.finish(lease,observed=time.time(),gateway='vps_gateway')
    assert repo.active_hosts()=={'vps_one'}
    assert len(store.list_jobs())==before
    assert repo.claim() is None
    assert repo.status('vps_one')['gateway_id']=='vps_gateway'


def test_worker_rejects_direct_transport_before_any_gateway_write(store,monkeypatch):
    _,repo=configured(store);calls=[];s=sample(monkeypatch);s['_transport']['mode']='wireguard'
    class Agent:
        def __init__(self,*_):pass
        def request(self,*_):return s
        def close(self):pass
    def http(**_):calls.append(True);raise AssertionError('must not export')
    assert HostMetricsRelay(store,None,agent_factory=Agent,http_factory=http).once()
    assert not calls and not repo.status('vps_one')['active']
    assert repo.status('vps_one')['last_error']=='ValueError'


def test_expired_lease_cannot_acknowledge(store):
    _,repo=configured(store);lease=repo.claim()
    with store.engine.begin() as c:c.execute(update(relays).values(lease_until=0))
    assert not repo.finish(lease,observed=time.time())
    assert not repo.status('vps_one')['active']


def test_collector_handoff_is_atomic_and_enqueued_once(store):
    ident,repo=configured(store)
    from platform_backend.modules.observability.repository import collectors
    with store.engine.begin() as c:
        c.execute(insert(collectors).values(host_id='vps_one',zone_id=ident,generation=1,enabled=1,job_id=None))
    lease=repo.claim();assert repo.finish(lease,observed=time.time())
    jobs=[j for j in store.list_jobs() if j['kind']=='observability.collector'];assert len(jobs)==1
    assert json.loads(jobs[0]['input'])['generation']==2
    with store.engine.begin() as c:c.execute(update(relays).values(next_at=0))
    lease=repo.claim();assert repo.finish(lease,observed=time.time())
    assert len([j for j in store.list_jobs() if j['kind']=='observability.collector'])==1


def test_native_collector_switch_keeps_containers_and_log_health():
    from platform_vps_worker.monitoring import render_host
    from platform_vps_worker.monitoring_logs import IMAGE
    catalog={'hosts':[{'id':'h','metricsTransport':'icmp'}],'projects':[],'workloads':[]}
    files,_=render_host({'id':'h','mesh_ip':'10.77.0.7'},catalog,'ab'*32,'http://10.77.0.1:30001',None,30001,'bcrypt',image='10.77.0.1:5443/' + IMAGE)
    settings=json.loads(files['collector.json'])
    assert 'hostmetrics' not in settings['receivers'] and 'metrics' not in settings['service']['pipelines']
    assert 'metrics/containers' in settings['service']['pipelines']
    assert 'metrics/log-forwarder' in settings['service']['pipelines']
    assert all(p['receivers'] for p in settings['service']['pipelines'].values())
