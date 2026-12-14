"""Platform control-plane traces gain only confirmed catalog attribution."""

import json
from datetime import UTC, datetime
from threading import Event, current_thread
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from sqlalchemy import delete, insert, update

from agent.src.infrastructure import tracing as agent_tracing
from platform_backend.app import create_app
from platform_backend.infrastructure import tracing
from platform_backend.modules.data.repository import bindings, clusters, resources
from platform_backend.modules.observability.models import ObservabilityZone, ZonePlacement
from platform_backend.modules.observability.monitoring_repository import MonitoringRepository, monitoring
from platform_backend.modules.observability.otlp_gateway import authenticate, tenant_id
from platform_backend.modules.observability.repository import ZoneRepository
from platform_backend.modules.projects.repository import applications, environments, projects, repositories
from platform_backend.modules.vps.repository import jobs
from platform_backend.modules.vps.tests.support import TOKEN, store


PROJECT = 'prj_platform'
OTHER = 'prj_other'
APPLICATION = 'app_platform'
ENVIRONMENT = 'env_platform_prod'
ZONE = 'obs_fixture'
ATTRIBUTES = {
    'platform.project.id': PROJECT,
    'platform.application.id': APPLICATION,
    'platform.environment.id': ENVIRONMENT,
    'deployment.environment.name': 'prod',
}


@pytest.fixture
def platform_scope(store, monkeypatch):
    monkeypatch.setenv('PLATFORM_TRACING_ENABLED', 'true')
    monkeypatch.delenv('PLATFORM_TRACE_PROJECT_ID', raising=False)
    monkeypatch.setattr(tracing, 'gethostname', lambda: 'fixture-node')
    repository = ZoneRepository(store)
    repository.create(ObservabilityZone(
        id=ZONE, name='Trace fixture', primary=ZonePlacement(vpsId='vps_one', failureDomain='qa'),
        createdAt=datetime.now(UTC), status='pending',
    ), {'primary': store.host('vps_one')})
    deployment, = repository.deployment_records(ZONE)
    with store.engine.begin() as connection:
        connection.execute(insert(projects), [
            {'id': PROJECT, 'slug': 'platform', 'observability_zone_id': ZONE, 'payload': '{}'},
            {'id': OTHER, 'slug': 'other', 'observability_zone_id': ZONE, 'payload': '{}'},
        ])
        connection.execute(insert(repositories), [
            {'id': 'repo_platform', 'payload': '{}', 'next_sync_at': 0},
            {'id': 'repo_other', 'payload': '{}', 'next_sync_at': 0},
        ])
        connection.execute(insert(applications), [
            {'id': APPLICATION, 'project_id': PROJECT, 'repository_id': 'repo_platform', 'slug': 'platform', 'payload': '{}'},
            {'id': 'app_other', 'project_id': OTHER, 'repository_id': 'repo_other', 'slug': 'other', 'payload': '{}'},
        ])
        connection.execute(insert(environments), [
            {'id': ENVIRONMENT, 'application_id': APPLICATION, 'kind': 'prod', 'payload': '{}'},
            {'id': 'env_platform_test', 'application_id': APPLICATION, 'kind': 'test', 'payload': '{}'},
            {'id': 'env_other_prod', 'application_id': 'app_other', 'kind': 'prod', 'payload': '{}'},
        ])
        connection.execute(insert(clusters).values(id='cluster_fixture', payload='{}'))
        connection.execute(insert(resources).values(id='res_platform', cluster_id='cluster_fixture',
            payload=json.dumps({'name': 'platform', 'platformInternal': True})))
        connection.execute(insert(bindings).values(id='binding_platform', resource_id='res_platform', project_id=PROJECT))
        connection.execute(update(jobs).where(jobs.c.id == deployment['job_id']).values(
            status='succeeded', fence=1, result=json.dumps({'bundleVersion': 24}),
        ))
    MonitoringRepository(store).save(ZONE, 'vps_one', PROJECT, 0, 'synthetic-only', '1')
    return bytes.fromhex(repository.signing_key(ZONE))


@pytest.mark.parametrize('explicit_project', [False, True])
def test_api_and_worker_send_attributed_otlp_under_the_same_project_tenant(
    store, platform_scope, monkeypatch, explicit_project,
):
    if explicit_project:
        monkeypatch.setenv('PLATFORM_TRACE_PROJECT_ID', PROJECT)
    received = []
    exported = {service: Event() for service in ('platform-api', 'platform-vps-worker')}
    attribution_threads = []
    controlling_thread = current_thread()
    read_attributes = tracing.PlatformTraceTargets._resource_attributes

    def record_thread(self, *args):
        attribution_threads.append(current_thread())
        return read_attributes(self, *args)

    monkeypatch.setattr(tracing.PlatformTraceTargets, '_resource_attributes', record_thread)

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ('10.77.0.1', 30001, 3)

        def request(self, method, path, body, headers):
            assert (method, path) == ('POST', '/v1/traces')
            assert headers['Content-Type'] == 'application/x-protobuf'
            assert authenticate(platform_scope, headers['Authorization']) == tenant_id(PROJECT)
            message = ExportTraceServiceRequest.FromString(body)
            for entry in message.resource_spans:
                resource = {attr.key: attr.value.string_value for attr in entry.resource.attributes}
                received.append(resource)
                exported[resource['service.name']].set()

        def getresponse(self):
            return SimpleNamespace(status=204)

        def close(self):
            pass

    # Exercise the actual background exporter without waiting two full
    # production intervals per test. Verify the configured delay first.
    original_tracing = tracing.Tracing

    def fast_tracing(*args, **kwargs):
        assert kwargs['batch_delay_ms'] == 10_000
        kwargs['batch_delay_ms'] = 100
        return original_tracing(*args, **kwargs)

    monkeypatch.setattr(tracing, 'Tracing', fast_tracing)
    monkeypatch.setattr(agent_tracing, 'HTTPConnection', Connection)
    with TestClient(create_app(store, TOKEN)) as api:
        response = api.get('/healthz')
        assert response.status_code == 200 and 'X-Trace-Id' in response.headers
        assert exported['platform-api'].wait(5)
    runtime = tracing.start_worker_tracing(store, 'platform-vps-worker')
    try:
        with agent_tracing.span('fixture operation', root=True):
            pass
        assert exported['platform-vps-worker'].wait(5)
    finally:
        tracing.stop_worker_tracing(runtime)

    assert {resource['service.name'] for resource in received} == {'platform-api', 'platform-vps-worker'}
    assert len(attribution_threads) == 2 and controlling_thread not in attribution_threads
    for resource in received:
        assert {k: v for k, v in resource.items() if not k.startswith('service.')} == ATTRIBUTES
        assert resource['service.instance.id'] == 'fixture-node'
        assert 'platform.service.id' not in resource


@pytest.mark.parametrize('obstacle', ['another-app', 'missing-prod', 'another-project', 'missing-monitoring'])
def test_unconfirmed_scope_leaves_project_token_and_plain_resource(store, platform_scope, monkeypatch, obstacle):
    with store.engine.begin() as connection:
        if obstacle == 'another-app':
            connection.execute(insert(repositories).values(id='second', payload='{}', next_sync_at=0))
            connection.execute(insert(applications).values(
                id='app_second', project_id=PROJECT, repository_id='second', slug='second', payload='{}',
            ))
        elif obstacle == 'missing-prod':
            connection.execute(delete(environments).where(environments.c.id == ENVIRONMENT))
        elif obstacle == 'missing-monitoring':
            connection.execute(delete(monitoring).where(monitoring.c.zone_id == ZONE))
    if obstacle == 'another-project':
        monkeypatch.setenv('PLATFORM_TRACE_PROJECT_ID', OTHER)

    runtime = tracing.create_tracing(store, 'platform-data-access-worker')
    try:
        (target,), attributes = runtime.targets.export_context()
        assert attributes == ()
        tenant = OTHER if obstacle == 'another-project' else PROJECT
        assert authenticate(platform_scope, 'Bearer ' + target.token) == tenant_id(tenant)
    finally:
        runtime.close()


def test_ambiguous_installed_project_does_not_select_tenant(store, platform_scope):
    with store.engine.begin() as connection:
        connection.execute(insert(bindings).values(id='binding_other', resource_id='res_platform', project_id=OTHER))
    targets = tracing.PlatformTraceTargets(store, enrich=True)
    assert targets.export_context() == ((), ())
    assert targets() == ()


def test_attribution_read_failure_keeps_project_tracing(store, platform_scope, monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError('Catalog read could not complete')

    monkeypatch.setattr(MonitoringRepository, 'get', unavailable)
    runtime = tracing.create_tracing(store, 'platform-api')
    try:
        (target,), attributes = runtime.targets.export_context()
        assert attributes == ()
        assert authenticate(platform_scope, 'Bearer ' + target.token) == tenant_id(PROJECT)
    finally:
        runtime.close()


def test_tracing_creation_does_not_query_catalog(store, platform_scope, monkeypatch):
    def fail_connect(*args, **kwargs):
        pytest.fail('A database checkout attempted before any export')

    monkeypatch.setattr(store.engine, 'connect', fail_connect)
    runtime = tracing.create_tracing(store, 'platform-api')
    runtime.close()


def test_agent_target_refresh_does_not_read_export_attribution(store, platform_scope, monkeypatch):
    def fail_attribution(*args, **kwargs):
        pytest.fail('An agent target lookup attempted Platform-only attribution')

    monkeypatch.setattr(tracing.PlatformTraceTargets, '_resource_attributes', fail_attribution)
    target, = tracing.PlatformTraceTargets(store)()
    assert authenticate(platform_scope, 'Bearer ' + target.token) == tenant_id(PROJECT)


def test_failed_target_refresh_retains_token_and_attributes_as_one_snapshot(store, platform_scope, monkeypatch):
    targets = tracing.PlatformTraceTargets(store, enrich=True)
    original = targets.export_context()

    def unavailable(*args):
        raise RuntimeError('Refresh failed')

    monkeypatch.setattr(targets, '_read', unavailable)
    targets.refresh_at = 0
    assert targets.export_context() == original
    (target,), attributes = original
    assert dict(attributes) == ATTRIBUTES
    assert authenticate(platform_scope, 'Bearer ' + target.token) == tenant_id(PROJECT)
