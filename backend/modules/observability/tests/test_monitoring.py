import json
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from time import time

import pytest
from fastapi.testclient import TestClient
from platform_backend.modules.observability import otlp_gateway as gateway
from platform_backend.modules.observability.monitoring_repository import MonitoringRepository
from platform_backend.modules.observability.models import ObservabilityZone, ZonePlacement
from platform_backend.modules.observability.repository import ZoneRepository
from platform_backend.modules.vps.tests.support import store as store
from platform_vps_worker.monitoring_bundle import render_monitoring, alert_rules
from platform_vps_worker.monitoring_logs import IMAGE, configured_image, render_logs
from datetime import datetime, UTC

TEST_IMAGE = '10.77.0.1:5443/' + IMAGE


def test_log_artifact_origin_is_configured_and_official_buggy_image_is_never_a_fallback():
    from platform_backend.common.errors import DomainError
    for server in ('10.77.0.2:5443', '10.88.0.9:5443'):
        assert configured_image(SimpleNamespace(image_registry=server)) == server + '/' + IMAGE
    for server in (None, '', '127.0.0.1:5443', 'https://10.77.0.1:5443', '8.8.8.8:443'):
        with pytest.raises(DomainError): configured_image(SimpleNamespace(image_registry=server))
    for unsafe in ('grafana/alloy:v1.21.1', '10.77.0.2:5443/platform/observability-alloy@sha256:' + '0'*64):
        with pytest.raises((ValueError, DomainError)):
            render_logs('ab'*32, {'id': 'qa'}, 'http://10.77.0.1:30001', [], [], None, image=unsafe)


def test_actual_host_worker_without_registry_fails_before_agent_rpc(monkeypatch):
    from platform_backend.common.errors import DomainError
    from platform_backend.settings import Settings
    from platform_vps_worker import monitoring as worker
    catalog = {'hosts': [], 'projects': [], 'workloads': []}
    config = SimpleNamespace(zoneId='qa-zone', generation=1, platformProjectId=None, platformApiVpsIds=[])
    monkeypatch.setattr(worker, 'is_staged', lambda *args, **kwargs: False)
    monkeypatch.setattr(worker, 'MonitoringRepository', lambda _: SimpleNamespace(
        get=lambda _: config, catalog=lambda _: catalog, credentials=lambda _: {'webPasswordHash': 'qa-hash'}))
    monkeypatch.setattr(worker, 'ZoneRepository', lambda _: SimpleNamespace(
        deployment_records=lambda _: [{'site': 'primary', 'id': 1, 'host_id': 'qa', 'mesh_ip': '10.77.0.1'}],
        signing_key=lambda _: 'ab'*32))
    monkeypatch.setattr(worker, 'active_host', lambda *_: ({'id': 'qa', 'mesh_ip': '10.77.0.1'}, None))
    monkeypatch.setattr(worker, 'AgentTasks', lambda _: pytest.fail('Unconfigured image must fail before RPC'))
    job = {'host_id': 'qa', 'input': json.dumps({'zoneId': config.zoneId, 'generation': 1, 'catalog': worker.catalog_digest(catalog)})}
    with pytest.raises(DomainError): worker.apply_monitoring.__wrapped__(SimpleNamespace(config=Settings()), job, host=True)


def test_collector_tokens_cannot_read_or_change_tenant_or_signal():
    key = bytes(range(32))
    value = 'Bearer ' + gateway.issue_collection_token(key, 'vps1', 'project1')
    for route in gateway.COLLECTION_ROUTES:
        assert gateway.authenticate_collection(key, value, route) == gateway.tenant_id('project1')
    for route in ['/read/metrics', '/v1/traces', '/internal/replica/v1/logs']:
        assert gateway.authenticate_collection(key, value, route) is None
    assert gateway.authenticate(key, value) is None
    assert gateway.authenticate(gateway.read_key(key), value) is None
    assert gateway.authenticate_host(key, value) is None
    assert gateway.authenticate_collection(b'x'*32, value, '/v1/logs') is None
    for original, replacement in [('project1','project2'),('vps1','vps2')]:
        forged = value.replace(gateway.tenant_id(original), gateway.tenant_id(replacement))
        assert gateway.authenticate_collection(key, forged, '/v1/logs') is None


@pytest.mark.parametrize('route,encoding', [('/loki/write','identity'),('/prometheus/write','snappy')])
def test_native_writes_keep_opaque_payload_and_credential_tenant(monkeypatch, route, encoding):
    key = bytes(range(32)); appended=[]; replies=[]
    handler = object.__new__(gateway.GatewayHandler)
    handler.server=SimpleNamespace(key=key,journal=SimpleNamespace(append=lambda *args, **kwargs:appended.append(args)),peer=None,ingestion_mode='two-receipt')
    handler.path=route;handler.headers=Message()
    payload=b'compressed-native-protobuf'
    handler.headers['Authorization']='Bearer '+gateway.issue_collection_token(key,'vps1','project1')
    handler.headers['X-Scope-OrgID']='another-tenant'
    handler.headers['Content-Type']='application/x-protobuf'
    handler.headers['Content-Encoding']=encoding
    handler.headers['Content-Length']=str(len(payload));handler.rfile=BytesIO(payload)
    handler.reply=lambda status,*args:replies.append(status)
    monkeypatch.setattr(gateway,'forward',lambda *args:(503,b''))
    handler.do_POST()
    assert replies==[200]
    assert appended==[(gateway.tenant_id('project1'),route,payload)]


def zone(store):
    value=ObservabilityZone(id='obs_test',name='Test',primary=ZonePlacement(vpsId='vps_one',failureDomain='primary'),status='pending',createdAt=datetime.now(UTC))
    ZoneRepository(store).create(value,{'primary':store.host('vps_one')})
    return value.id


def test_monitoring_secrets_are_encrypted_and_revisions_are_monotonic(store):
    ident=zone(store);repository=MonitoringRepository(store)
    first=repository.save(ident,'vps_one',None,0,'123:private-token','123')
    assert first.generation==1
    assert 'token' not in first.model_dump_json()
    with store.engine.connect() as c:
        raw=c.exec_driver_sql('SELECT credential FROM observability_monitoring').scalar_one()
        assert 'private-token' not in raw
    second=repository.desired_catalog(ident,'first')
    assert second.generation==1
    assert repository.desired_catalog(ident,'first').generation==1
    third=repository.desired_catalog(ident,'second')
    assert third.generation==2
    from platform_backend.common.errors import DomainError
    with pytest.raises(DomainError,match='changed'):
        repository.save(ident,'vps_one',None,1,'123:other','123')
    assert repository.credentials(ident)['token']=='123:private-token'


def test_native_config_is_private_scoped_and_contains_only_health_resource_alerts():
    config=SimpleNamespace(vpsId='vps_mon',zoneId='obs_test',platformProjectId=None,platformApiVpsIds=[])
    credentials={'token':'private-token','chatId':'123','webPassword':'private-password','webPasswordHash':'bcrypt-hash'}
    files=render_monitoring('10.77.0.7','http://10.77.0.1:30001','ab'*32,config,credentials,{'hosts':[],'workloads':[],'projects':[{'id':'p1'}]})
    compose=json.loads(files['compose.json']);prom=json.loads(files['prometheus.json'])
    assert all(port['host_ip']=='10.77.0.7' for s in compose['services'].values() for port in s.get('ports',[]))
    assert 'private-token' not in files['prometheus.json']+files['alertmanager.json']
    assert not any('telegram-token' in m for m in compose['services']['prometheus']['volumes'])
    assert compose['networks']['monitoring']['driver_opts']['com.docker.network.driver.mtu']=='1000'
    assert all(v['networks']==['monitoring'] for v in compose['services'].values())
    assert len(prom['remote_write'])==2
    assert prom['remote_write'][1]['write_relabel_configs']==[{'source_labels':['platform_project_id'],'regex':'p1','action':'keep'}]
    assert 'send_resolved' in files['alertmanager.json']
    assert all(rule['for'] for rule in alert_rules()['groups'][0]['rules'])


def test_docker_logs_route_by_authoritative_instance_not_user_tenant_label():
    workloads=[{'instanceId':'di_one','labels':{'platform_project_id':'p1','service_name':'Backend'}}]
    files, service=render_logs('ab'*32,{'id':'vps_one'},'http://10.77.0.1:30001',[{'id':'p1'},{'id':'p2'}],workloads,None,image=TEST_IMAGE)
    assert 'di_one' in files['logs.alloy']
    assert gateway.tenant_id('p2')[:16] not in files['logs.alloy'] # no containers for the second project
    assert 'credentials_file' in files['logs.alloy']
    assert 'log-token-p_' + gateway.tenant_id('p1')[:16] in files
    assert files['log-token-p_' + gateway.tenant_id('p1')[:16]] not in files['logs.alloy']
    assert '/var/run/docker.sock:/var/run/docker.sock:ro' in service['volumes']


@pytest.mark.parametrize('observation,expected', [
    (json.dumps({'memory': {'totalBytes': 4 * 1024**3}}), '512m'),
    (json.dumps({'memory': {'totalBytes': 8 * 1024**3, 'availableBytes': 1}}), '512m'),
    (json.dumps({'memory': {'totalBytes': 4 * 1024**3 - 1, 'availableBytes': 8 * 1024**3}}), '192m'),
    ('{}', '192m'), (None, '192m'), ('not-json', '192m'), ('null', '192m'),
    ('[]', '192m'), ('{"memory":null}', '192m'),
    ('{"memory":{"totalBytes":"8589934592"}}', '192m'),
    ('{"memory":{"totalBytes":4294967296.0}}', '192m'),
    ('{"memory":{"totalBytes":true}}', '192m'),
    ('{"memory":{"totalBytes":-1}}', '192m'),
])
def test_log_memory_policy_uses_raw_total_ram_without_changing_collector_contents(monkeypatch, observation, expected):
    monkeypatch.setattr('platform_vps_worker.monitoring_logs.issue_collection_token', lambda *args: 'qa-token')
    baseline_files, baseline = render_logs('ab'*32, {'id': 'vps_one'}, 'http://10.77.0.1:30001', [], [], None,image=TEST_IMAGE)
    assert baseline['mem_limit'] == '192m'
    files, service = render_logs('ab'*32, {'id': 'vps_one', 'observation': observation}, 'http://10.77.0.1:30001', [], [], None,image=TEST_IMAGE)
    assert service == {**baseline, 'mem_limit': expected}
    assert service['environment']['GOMEMLIMIT'] == '128MiB'
    assert files == baseline_files


def test_http_metrics_require_dedicated_monitoring_credential_and_use_route_templates(store):
    from fastapi import FastAPI
    from platform_backend.api.common.telemetry_metrics import install_metrics
    ident=zone(store);repository=MonitoringRepository(store)
    repository.save(ident,'vps_one',None,0,'123:private-token','123')
    credential=repository.credentials(ident)['metricsToken']
    app=FastAPI();install_metrics(app,store)
    @app.get('/items/{item_id}')
    def item(item_id:str):return {'ok':True}
    with TestClient(app) as client:
        assert client.get('/items/sensitive-value').status_code==200
        assert client.get('/internal/metrics').status_code==401
        assert client.get('/internal/metrics',headers={'Authorization':'Bearer '+repository.credentials(ident)['webPassword']}).status_code==401
        response=client.get('/internal/metrics',headers={'Authorization':'Bearer '+credential})
        assert response.status_code==200
        assert 'http_route="/items/{item_id}"' in response.text
        assert 'sensitive-value' not in response.text
        assert 'http_server_active_requests 0.0' in response.text
        assert credential not in response.text


def test_monitoring_reader_is_infrastructure_only_and_cannot_write_or_use_grafana_tokens():
    key=bytes(range(32));token='Bearer '+gateway.issue_monitoring_token(key,'vps_monitor')
    assert gateway.authenticate_monitoring(key,token)==gateway.tenant_id(gateway.INFRASTRUCTURE_SCOPE)
    assert gateway.authenticate(key,token) is None
    assert gateway.authenticate_collection(key,token,'/prometheus/write') is None
    assert gateway.authenticate_monitoring(b'x'*32,token) is None
    for other in (gateway.issue_collection_token(key,'vps_monitor','p1'),gateway.issue_host_token(key,'vps_monitor'),gateway.issue_token(gateway.read_key(key),'p1',int(time())+30)):
        assert gateway.authenticate_monitoring(key,'Bearer '+other) is None


def test_remote_read_preserves_streamed_response_and_never_queues_queries(monkeypatch):
    from threading import BoundedSemaphore
    key=bytes(range(32));handler=object.__new__(gateway.GatewayHandler)
    handler.server=SimpleNamespace(key=key,journal=SimpleNamespace(append=lambda *args:pytest.fail('Read must not enter the journal')),peer=None,read_slots=BoundedSemaphore(1))
    handler.path='/prometheus/read';handler.headers=Message()
    for name,value in {'Authorization':'Bearer '+gateway.issue_monitoring_token(key,'vps_mon'),'Content-Type':'application/x-protobuf','Content-Encoding':'snappy','Content-Length':'4'}.items():handler.headers[name]=value
    handler.rfile=BytesIO(b'data');reply=[];handler.reply=lambda *args,**kwargs:reply.append((args,kwargs))
    def upstream(host,port,path,data,headers,*,response_headers):
        assert headers=={'X-Scope-OrgID':gateway.tenant_id(gateway.INFRASTRUCTURE_SCOPE)}
        assert (host,port,path,data)==('mimir',9009,'/prometheus/api/v1/read',b'data')
        response_headers['Content-Type']='application/x-streamed-protobuf; proto=prometheus.ChunkedReadResponse'
        return 200,b'opaque-framed-response'
    monkeypatch.setattr(gateway,'post',upstream)
    handler.do_POST()
    assert reply==[((200,b'opaque-framed-response'),{'content_type':'application/x-streamed-protobuf; proto=prometheus.ChunkedReadResponse','content_encoding':None})]


def test_core_compose_logs_and_metrics_belong_to_platform_project():
    import re
    from platform_vps_worker.monitoring import render_host
    labels={'platform_project_id':'prj_platform','platform_application_id':'app_platform','platform_environment_id':'env_platform','application':'Platform'}
    catalog={'projects':[{'id':'prj_platform'}],'workloads':[], 'coreLabels':labels}
    files,_=render_host({'id':'vps_core','mesh_ip':'10.77.0.5'},catalog,'ab'*32,'http://10.77.0.1:30001','prj_platform',30001,'$2b$10$fake',image=TEST_IMAGE)
    log_rules=[json.loads(line.split('=',1)[1].strip()) for line in files['logs.alloy'].splitlines() if line.startswith('regex = ')]
    assert any(re.fullmatch(pattern,'/pd-ctl-5eb2ce291c7d227d-api-1') for pattern in log_rules)
    config=json.loads(files['collector.json'])
    statements=config['processors']['transform/workloads']['metric_statements'][0]['statements']
    assert any('pd-' in statement and 'platform.project.id' in statement for statement in statements)
    assert any('app_platform' in statement for statement in statements)
    assert config['exporters']['prometheus']['auth']['authenticator']=='basicauth/metrics'
    assert 'logs' not in config['service']['pipelines']
    assert 'journald' not in config['receivers'] and 'filelog/docker' not in config['receivers']
    assert config['extensions']['basicauth/metrics']['htpasswd']['inline']=='platform:$2b$10$fake'
    assert 'wal {' in files['logs.alloy']
    assert config['service']['telemetry']['metrics']['readers'][0]['pull']['exporter']['prometheus'] == {'host':'127.0.0.1','port':19467}
    compose=json.loads(files['compose.json'])
    assert compose['services']['logs']['cap_add']==['DAC_READ_SEARCH']


def test_platform_metrics_include_rejected_http_requests_without_raw_paths(store):
    from platform_backend.app import create_app
    from prometheus_client import generate_latest
    app=create_app(store)
    with TestClient(app) as client:
        assert client.get('/api/v1/vps').status_code==401
    body=generate_latest(app.state.http_metrics.registry).decode()
    assert 'http_route="/api/v1/vps"' in body
    assert 'http_response_status_code="401"' in body


@pytest.mark.parametrize('replicated',[False,True])
def test_healthy_single_site_acknowledges_backend_without_spool_writes(monkeypatch,replicated):
    key=bytes(range(32));handler=object.__new__(gateway.GatewayHandler);appended=[];replies=[];forwarded=[]
    handler.server=SimpleNamespace(key=key,journal=SimpleNamespace(append=lambda *args, **kwargs:appended.append(args),replicated=lambda ident:None),peer=('peer',4318) if replicated else None,ingestion_mode='two-receipt')
    handler.path='/v1/logs';handler.headers=Message()
    for name,value in {'Authorization':'Bearer '+gateway.issue_token(key,'p1',int(time())+60),'Content-Type':'application/x-protobuf','Content-Length':'4'}.items():handler.headers[name]=value
    handler.rfile=BytesIO(b'data');handler.reply=lambda status,*args:replies.append(status);handler.replicate=lambda *args:True
    monkeypatch.setattr(gateway,'forward',lambda *args:(forwarded.append(args) or (200,b'')))
    handler.do_POST()
    assert replies==[200]
    assert bool(appended)==replicated
    assert bool(forwarded)!=replicated


def test_gateway_liveness_does_not_open_the_receipt_database():
    handler=object.__new__(gateway.GatewayHandler);handler.path='/healthz';replies=[]
    handler.server=SimpleNamespace(journal=SimpleNamespace(connection=lambda:pytest.fail('Liveness must not access the database')))
    handler.reply=lambda status,*args:replies.append(status)
    handler.do_GET()
    assert replies==[204]


def test_live_logs_do_not_wait_for_initial_docker_history():
    files, _ = render_logs('ab'*32, {'id':'vps_one'}, 'http://10.77.0.1:30001', [], [], None,image=TEST_IMAGE)
    config = files['logs.alloy']
    assert 'older_than = "1h"' in config
    assert config.index('stage.drop {') < config.index('stage.json {')
    assert 'target_label = "container_id"' in config
    assert 'relabel_rules = loki.relabel.container_identity.rules' in config
    # Separate active WAL, retaining the old writer and its volume for draining.
    import re
    writers = re.findall(r'loki.write "([^"]+)"', config)
    assert len(writers) == 2
    old = next(name for name in writers if not name.endswith('_live'))
    assert old + '_live' in writers
    assert 'forward_to = [loki.write.' + old + '_live.receiver]' in config
    assert 'forward_to = [loki.write.' + old + '.receiver]' not in config
