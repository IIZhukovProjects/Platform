import json
import time
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import insert, update

from agent.src.modules.public_proxy import render
from agent.src.tasks.public_proxy import Route as AgentRoute
from platform_backend.modules.traffic.models import Route
from platform_backend.modules.traffic.repository import nodes, pools
from platform_backend.modules.observability.models import ObservabilityZone, ZonePlacement
from platform_backend.modules.observability.repository import ZoneRepository, ingestion_port
from platform_backend.modules.vps.repository import hosts, jobs
from .test_control import setup, store, ADMIN


@pytest.mark.parametrize('bad', [dict(stripPrefix=True, pathPrefix='/otlp'), dict(allowedMethods=[]),
    dict(allowedMethods=['POST', 'POST']), dict(allowedMethods=['POST;return 200']), dict(allowedMethods=['TRACE']),
    dict(maxBodyBytes=True), dict(maxBodyBytes=0), dict(maxBodyBytes=64 * 1024**2 + 1),
    dict(upstreamTimeoutSeconds=True), dict(upstreamTimeoutSeconds=0), dict(upstreamTimeoutSeconds=301),
    dict(upstreamTimeoutSeconds=1.5)])
def test_route_options_are_bounded_and_validated_by_both_sides(bad):
    value = {**dict(hostname='platform.example.com', pathPrefix='/otlp/obs_test/', backendPoolId='upstream', tls='automatic'), **bad}
    for model, extra in [(Route, dict(id='route')), (AgentRoute, {})]:
        with pytest.raises(ValidationError):
            model.model_validate({**value, **extra})


def test_old_routes_keep_old_nginx_directives_and_optins_are_explicit():
    from agent.tests.test_public_proxy import spec
    baseline = render(spec(), 'qa')
    assert 'non_idempotent' not in baseline and 'limit_except' not in baseline
    assert 'proxy_pass http://u_api;' in baseline
    assert 'proxy_connect_timeout 3s; proxy_read_timeout 60s;' in baseline
    assert 'proxy_send_timeout' not in baseline
    current = spec()
    current.routes[0].pathPrefix = '/otlp/obs_test/'
    current.routes[0].stripPrefix = current.routes[0].retryNonIdempotent = True
    current.routes[0].allowedMethods = ['POST']
    current.routes[0].upstreamTimeoutSeconds = 5
    text = render(current, 'qa')
    assert 'proxy_pass http://u_api/;' in text
    assert 'http_504 non_idempotent;' in text
    assert 'limit_except POST { deny all; }' in text
    assert 'proxy_read_timeout 5s;' in text and 'proxy_send_timeout 5s;' in text


@pytest.mark.parametrize('option', [dict(allowedMethods=['POST']), dict(stripPrefix=True),
    dict(retryNonIdempotent=True), dict(maxBodyBytes=4 * 1024**2), dict(upstreamTimeoutSeconds=5)])
def test_legacy_wire_omits_default_options_and_new_feature_is_checked_before_handoff(setup, store, monkeypatch, option):
    from platform_vps_worker import traffic
    from platform_backend.common.errors import DomainError
    service, spec = setup
    pool = service.create(ADMIN, spec)
    payload = traffic.configuration(service.repository, pool, spec.nodes[0])
    assert not {'stripPrefix', 'retryNonIdempotent', 'allowedMethods', 'maxBodyBytes', 'upstreamTimeoutSeconds'} & payload['routes'][0].keys()
    for key, value in option.items():
        setattr(spec.routes[0], key, value)
    pool = service.update(ADMIN, pool.id, spec, pool.revision)
    job = store.get_job(service.repository.assignment('vps_one')['job_id'])
    request = json.loads(job['input'])
    request.update(oldPoolId='edge_' + 'a' * 32, oldRevision=1)
    job['input'] = json.dumps(request)
    closed = []
    class Agents:
        def __init__(self, _): pass
        def client(self, host):
            from types import SimpleNamespace
            return SimpleNamespace(request=lambda *args: dict(version=1, features=['public-proxy-v1']), close=lambda: closed.append(True))
        def call(self, *args, **kwargs):
            pytest.fail('A listener was touched before the route-options feature check')
    monkeypatch.setattr(traffic, 'AgentTasks', Agents)
    with pytest.raises(DomainError, match='Upgrade proxy agent'):
        traffic.apply_proxy(store, job)
    assert closed == [True]


@pytest.fixture
def endpoint(setup, store):
    service, spec = setup
    store.config = replace(store.config, public_url='https://platform.example.com')
    second = {**store.host('vps_one'), 'id': 'vps_two', 'mesh_ip': '10.77.0.2', 'name': 'two'}
    with store.engine.begin() as c:
        c.execute(insert(hosts).values(**second))
    zones = ZoneRepository(store)
    zone = ObservabilityZone(id='obs_test', name='OTLP', primary=ZonePlacement(vpsId='vps_one', failureDomain='a'),
        recovery=ZonePlacement(vpsId='vps_two', failureDomain='b'), ingestionMode='available-site', status='deployed',
        createdAt=datetime.now(timezone.utc))
    zones.create(zone, {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')})
    rows = zones.deployment_records(zone.id)
    expected = {(r['host_id'], r['mesh_ip'], ingestion_port(r['id'])) for r in rows}
    spec.nodes.append(spec.nodes[0].model_copy(update=dict(vpsId='vps_two', bindAddress='192.0.2.2')))
    spec.backends[0].replicas = [dict(id='gw' + str(i), vpsId=h, port=port) for i, (h, ip, port) in enumerate(sorted(expected))]
    # validate_assignment does not convert arbitrary list members on model_copy.
    from platform_backend.modules.traffic.models import Replica
    spec.backends[0].replicas = [Replica.model_validate(r) for r in spec.backends[0].replicas]
    spec.routes = [Route(id='otlp', hostname='platform.example.com', pathPrefix='/otlp/obs_test/', backendPoolId='api',
        tls='automatic', stripPrefix=True, retryNonIdempotent=True, allowedMethods=['POST'], maxBodyBytes=4 * 1024**2,
        upstreamTimeoutSeconds=5)]
    pool = service.create(ADMIN, spec)
    repo = service.repository
    repo.save_certificate(pool.id, 'platform.example.com', {'qa': 'certificate-metadata-only'}, time.time() + 86400)
    with store.engine.begin() as c:
        for row in rows:
            c.execute(update(jobs).where(jobs.c.id == row['job_id']).values(status='succeeded',
                result=json.dumps(dict(bundleVersion=20, ingestionMode='available-site'))))
        for assignment in c.execute(nodes.select().where(nodes.c.pool_id == pool.id)).mappings():
            c.execute(update(nodes).where(nodes.c.host_id == assignment['host_id']).values(applied_revision=pool.revision,
                observation=json.dumps(dict(state='running', revision=pool.revision, checkedAt=time.time()))))
            c.execute(update(jobs).where(jobs.c.id == assignment['job_id']).values(status='succeeded',
                result=json.dumps(dict(certificates=[dict(hostname='platform.example.com', status='ready')]))))
    return repo, pool, zone, expected


def test_only_proven_canonical_write_route_is_published(endpoint):
    repo, pool, zone, expected = endpoint
    assert repo.public_otlp_endpoint(zone.id, expected) == 'https://platform.example.com/otlp/obs_test'
    assert repo.public_otlp_endpoint(zone.id, {('fake', '10.77.0.9', 30000), *list(expected)[:1]}) is None


@pytest.mark.parametrize('changed', ['hostname', 'methods', 'strip', 'retry', 'port', 'shadow', 'certificate', 'all-down', 'body-limit', 'slow-timeout', 'default-timeout'])
def test_incomplete_or_spoofed_route_never_receives_runtime_credentials(endpoint, changed):
    repo, pool, zone, expected = endpoint
    value = pool.spec.model_dump()
    route = value['routes'][0]
    if changed == 'hostname': route['hostname'] = 'attacker.example.com'
    elif changed == 'methods': route['allowedMethods'] = ['GET', 'POST']
    elif changed == 'strip': route['stripPrefix'] = False
    elif changed == 'retry': route['retryNonIdempotent'] = False
    elif changed == 'port': value['backends'][0]['replicas'][0]['port'] += 1
    elif changed == 'body-limit': route['maxBodyBytes'] = 1024**2
    elif changed == 'slow-timeout': route['upstreamTimeoutSeconds'] = 6
    elif changed == 'default-timeout': route['upstreamTimeoutSeconds'] = None
    elif changed == 'shadow': value['routes'].append({**route, 'id': 'shadow', 'pathPrefix': route['pathPrefix'] + 'v1/'})
    with repo.engine.begin() as c:
        if changed == 'certificate':
            from platform_backend.modules.traffic.repository import certificates
            c.execute(update(certificates).values(expires_at=0))
        elif changed == 'all-down':
            c.execute(update(nodes).values(observation=json.dumps(dict(state='unavailable', checkedAt=time.time(), revision=pool.revision))))
        else:
            c.execute(update(pools).where(pools.c.id == pool.id).values(payload=json.dumps(value)))
    assert repo.public_otlp_endpoint(zone.id, expected) is None


@pytest.mark.parametrize('failed', ['vps_one', 'vps_two'])
def test_stable_url_survives_either_site_and_ingress_outage(endpoint, failed):
    repo, pool, zone, expected = endpoint
    repo.store.save_host(failed, status='degraded')
    with repo.engine.begin() as c:
        c.execute(update(nodes).where(nodes.c.host_id == failed).values(observation=json.dumps(
            dict(state='unavailable', revision=pool.revision, checkedAt=0))))
    assert repo.public_otlp_endpoint(zone.id, expected) == 'https://platform.example.com/otlp/obs_test'


def test_pending_retry_does_not_forget_proven_applied_route(endpoint):
    repo, pool, zone, expected = endpoint
    repo.retry(pool.id, ADMIN)
    assert repo.public_otlp_endpoint(zone.id, expected) == 'https://platform.example.com/otlp/obs_test'


def test_gateway_retry_does_not_forget_its_last_proven_configuration(endpoint):
    repo, pool, zone, expected = endpoint
    ZoneRepository(repo.store).configure(zone.id, zone.recovery, 'available-site', 1,
        {'primary': repo.store.host('vps_one'), 'recovery': repo.store.host('vps_two')})
    assert repo.public_otlp_endpoint(zone.id, expected) == 'https://platform.example.com/otlp/obs_test'


@pytest.mark.parametrize('missing', ['public-proxy-page-v1', 'public-proxy-route-options-v1', 'public-proxy-failover-v1'])
def test_combined_features_are_rechecked_before_actual_task_post(setup, store, monkeypatch, missing):
    from types import SimpleNamespace
    from platform_vps_worker import traffic
    from platform_backend.common.errors import DomainError
    from platform_backend.modules.traffic.models import Replica, UnavailablePage
    service, spec = setup
    spec.unavailablePage = UnavailablePage(title='Unavailable', message='Try later')
    spec.routes[0].allowedMethods = ['POST']
    spec.backends[0].replicas.append(Replica(id='backup', vpsId='vps_one', port=8082, backup=True))
    pool = service.create(ADMIN, spec)
    job = store.get_job(service.repository.assignment('vps_one')['job_id'])
    required = {'public-proxy-page-v1', 'public-proxy-route-options-v1', 'public-proxy-failover-v1'}
    reads = []
    class Client:
        def request(self, method, path, *body):
            assert method == 'GET', 'A task was POSTed after the agent lost a required capability'
            reads.append(path)
            return {'version': 1, 'features': sorted(required if len(reads) == 1 else required - {missing})}
        def close(self): pass
    monkeypatch.setattr(traffic.AgentTasks, 'client', lambda self, host: Client())
    with pytest.raises(DomainError, match=missing):
        traffic.apply_proxy(store, job)
    assert len(reads) == 2


def test_combined_features_are_also_passed_to_restore_after_listener_handoff(setup, store, monkeypatch):
    from types import SimpleNamespace
    from platform_vps_worker import traffic
    from platform_backend.modules.traffic.models import Replica, UnavailablePage
    service, spec = setup
    spec.unavailablePage = UnavailablePage(title='Unavailable', message='Try later')
    spec.routes[0].allowedMethods = ['POST']
    spec.backends[0].replicas.append(Replica(id='backup', vpsId='vps_one', port=8082, backup=True))
    pool = service.create(ADMIN, spec)
    job = store.get_job(service.repository.assignment('vps_one')['job_id'])
    job['input'] = json.dumps({**json.loads(job['input']), 'oldPoolId': 'edge_' + 'a'*32, 'oldRevision': 1})
    required = ('public-proxy-failover-v1', 'public-proxy-page-v1', 'public-proxy-route-options-v1')
    calls = []
    class Agents:
        def __init__(self, _): pass
        def client(self, host):
            return SimpleNamespace(request=lambda *args: {'version': 1, 'features': required}, close=lambda: None)
        def call(self, *args, **kwargs):
            calls.append((args[4], kwargs['feature']))
            if args[4] == 'apply-public-proxy': raise RuntimeError('Apply failed after release')
            return {}
    monkeypatch.setattr(traffic, 'AgentTasks', Agents)
    with pytest.raises(RuntimeError, match='Apply failed'):
        traffic.apply_proxy(store, job)
    assert calls == [('release-old-public-listener', 'public-proxy-v1'),
                     ('apply-public-proxy', required), ('restore-old-public-listener', required)]
