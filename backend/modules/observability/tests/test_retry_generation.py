"""Operator supplied native-fence floors only advance controller generations."""

import json
import os
import time
from copy import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.engine import make_url

from platform_backend.api.tests.support import api, store
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.observability.models import ObservabilityZone, ZonePlacement, ZoneDeployment
from platform_backend.modules.observability.repository import ZoneRepository, deployments
from platform_backend.modules.observability.zones import ZoneService
from platform_backend.modules.vps.repository import jobs

ADMIN = Principal('qa-operator', True, session_id='qa-session')


def seed_deployment(repo):
    zone = ObservabilityZone(id='obs_retry', name='Retry QA',
        primary=ZonePlacement(vpsId='vps_one', failureDomain='qa-a'),
        status='pending', createdAt=datetime.now(UTC))
    repo.create(zone, {'primary': {'id': 'vps_one', 'mesh_ip': '10.77.0.1'}})
    row = repo.deployment_records(zone.id)[0]
    with repo.engine.begin() as c:
        c.execute(update(deployments).where(deployments.c.id == row['id']).values(generation=16))
        c.execute(update(jobs).where(jobs.c.id == row['job_id']).values(status='failed'))
    return repo, repo.deployment_records(zone.id)[0]


@pytest.fixture
def deployment(store):
    return seed_deployment(ZoneRepository(store))


def retry(repo, **kwargs):
    return repo.retry('obs_retry', 'primary', expected_generation=16,
        advance_beyond_fence=17000001, actor=ADMIN, **kwargs)


def test_native_floor_only_moves_forward_preserves_history_and_actor(deployment, tmp_path):
    from agent.src.settings import Settings
    from agent.src.tasks.data_runtime import DataRuntime

    repo, before = deployment
    original = repo.store.get_job(before['job_id'])
    runtime = DataRuntime(Settings.load(tmp_path / 'native', 'qa-only-agent-token-long-enough'))
    try:
        with runtime.instance('obs_retry-primary', 17000001) as native:
            native.joinpath('retained.txt').write_text('unchanged')
        with pytest.raises(ValueError, match='Stale operation fence'):
            with runtime.instance('obs_retry-primary', 16000001):
                pytest.fail('A stale fence must not enter the native instance')
        retry(repo)
        after = repo.deployment_records('obs_retry')[0]
        assert after['generation'] == 18
        assert after['credential'] == before['credential']
        assert repo.store.get_job(before['job_id']) == original
        job = repo.store.get_job(after['job_id'])
        assert (job['actor_user_id'], job['actor_session_id']) == ('qa-operator', 'qa-session')
        assert json.loads(job['input'])['operatorFenceFloor'] == {
            'expectedGeneration': 16, 'advanceBeyondFence': 17000001}
        assert native.joinpath('fence').read_text() == '17000001'  # Controller repair has no native side effects.
        with runtime.instance('obs_retry-primary', after['generation'] * 1000000 + 1):
            assert native.joinpath('retained.txt').read_text() == 'unchanged'
    finally:
        runtime.close()


@pytest.mark.parametrize('status', ['queued', 'running', 'cancel_requested'])
def test_active_floor_retry_is_refused_without_writes(deployment, status):
    repo, before = deployment
    with repo.engine.begin() as c:
        c.execute(update(jobs).where(jobs.c.id == before['job_id']).values(status=status))
    with pytest.raises(DomainError) as error:
        retry(repo)
    assert error.value.code == 'conflict'
    assert repo.deployment_records('obs_retry')[0] == before


def test_concurrent_floor_cas_has_one_winner_and_one_new_job(deployment):
    repo, before = deployment
    barrier = Barrier(2)
    def submit():
        barrier.wait()
        try:
            retry(ZoneRepository(repo.store))
            return 'accepted'
        except DomainError as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: submit(), range(2)))
    assert sorted(results) == ['accepted', 'revision_mismatch']
    assert repo.deployment_records('obs_retry')[0]['generation'] == 18
    with repo.engine.connect() as c:
        assert len(list(c.scalars(select(jobs.c.id).where(jobs.c.kind == 'observability.deploy')))) == 2


@pytest.mark.parametrize('fence,generation', [(1, 17), (16000000, 17), (17000001, 18),
    ((2**31 - 1) * 1000000 - 1, 2**31 - 1)])
def test_floor_bound_and_no_generation_lowering(deployment, fence, generation):
    repo, _ = deployment
    repo.retry('obs_retry', 'primary', expected_generation=16, advance_beyond_fence=fence, actor=ADMIN)
    assert repo.deployment_records('obs_retry')[0]['generation'] == generation
    assert generation * 1000000 + 1 > fence


@pytest.mark.parametrize('kwargs', [
    {'expected_generation': 16}, {'advance_beyond_fence': 1},
    {'expected_generation': True, 'advance_beyond_fence': 1},
    {'expected_generation': 16, 'advance_beyond_fence': True},
    {'expected_generation': 16, 'advance_beyond_fence': 2**63},
    {'expected_generation': 16, 'advance_beyond_fence': 2**63 - 1},
])
def test_invalid_or_unrepresentable_pair_has_no_side_effects(deployment, kwargs):
    repo, before = deployment
    with pytest.raises(DomainError) as error:
        repo.retry('obs_retry', 'primary', actor=ADMIN, **kwargs)
    assert error.value.code == 'invalid_input'
    assert repo.deployment_records('obs_retry')[0] == before


def test_global_command_and_zone_manage_are_both_required(deployment):
    repo, _ = deployment
    service = ZoneService(repo, None, repo.store.host, repo.store.get_job, repo.store.decrypt)
    for grants in [(), (('platform', None, ('observability.zone.manage',)),),
        (('platform', None, ('vps.command',)),),
        (('platform', None, ('observability.zone.manage',)), ('project', 'project', ('vps.command',)))]:
        actor = Principal('restricted', False, grants, session_id='session')
        with pytest.raises(DomainError) as error:
            service.retry(actor, 'obs_retry', 'primary', expected_generation=16, advance_beyond_fence=17000001)
        assert error.value.code == 'forbidden'
    actor = Principal('operator', False, (('platform', None, ('observability.zone.manage', 'vps.command')),),
        session_id='session')
    assert service.retry(actor, 'obs_retry', 'primary', expected_generation=16,
        advance_beyond_fence=17000001)[0].status == 'queued'


def test_floor_still_obeys_reconciliation_scope(deployment, monkeypatch):
    repo, before = deployment
    monkeypatch.setattr(repo.store, 'config', SimpleNamespace(observability_reconcile_vps_ids=frozenset()))
    with pytest.raises(DomainError, match='outside reconciliation scope'):
        retry(repo)
    assert repo.deployment_records('obs_retry')[0] == before


def test_legacy_retry_needs_only_zone_manage_and_keeps_old_job_shape(deployment):
    repo, _ = deployment
    service = ZoneService(repo, None, repo.store.host, repo.store.get_job, repo.store.decrypt)
    actor = Principal('manager', False, (('platform', None, ('observability.zone.manage',)),))
    service.retry(actor, 'obs_retry', 'primary')
    after = repo.deployment_records('obs_retry')[0]
    job = repo.store.get_job(after['job_id'])
    assert after['generation'] == 17
    assert job['actor_user_id'] is None and job['actor_session_id'] is None
    assert set(json.loads(job['input'])) == {'zoneId', 'site', 'bundleVersion'}


def test_human_floor_success_remains_available_after_later_failed_legacy_retry(deployment):
    repo, _ = deployment
    retry(repo)
    owned = repo.deployment_records('obs_retry')[0]
    result = {'bundleVersion': 20, 'ingestionMode': 'available-site'}
    with repo.engine.begin() as c:
        c.execute(update(jobs).where(jobs.c.id == owned['job_id']).values(status='succeeded', result=json.dumps(result)))
        repo._enqueue(c, owned['id'], owned['host_id'], 'obs_retry', 'primary', 19)
    failed = repo.deployment_records('obs_retry')[0]
    with repo.engine.begin() as c:
        c.execute(update(jobs).where(jobs.c.id == failed['job_id']).values(status='failed'))
        # A newer idempotency marker is insufficient proof without exact input.
        wrong = repo.store.enqueue(owned['host_id'], 'observability.deploy',
            {'zoneId': 'other-zone', 'site': 'primary'}, 'obs_retry:primary:100', connection=c)
        c.execute(update(jobs).where(jobs.c.id == wrong['id']).values(status='succeeded', result='{"bundleVersion":999}'))
    assert repo.applied_result(failed, repo.store.get_job(failed['job_id'])) == result


def test_retry_no_nested_checkout_with_pool_one(deployment, monkeypatch):
    repo, _ = deployment
    engine = create_engine(repo.engine.url, pool_size=1, max_overflow=0, pool_timeout=.05)
    monkeypatch.setattr(repo, 'engine', engine)
    monkeypatch.setattr(repo.store, 'engine', engine)
    try:
        retry(repo)
        assert repo.deployment_records('obs_retry')[0]['generation'] == 18
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize('body', [None, 'null', {}, {'expectedGeneration': None, 'advanceBeyondFence': None}])
def test_http_omitted_null_empty_retry_keeps_old_contract(api, deployment, body):
    repo, _ = deployment
    path = '/api/v1/observability/zones/obs_retry/deployments/primary/retry'
    if body is None:
        result = api.post(path)
    elif body == 'null':
        result = api.post(path, content='null', headers={'Content-Type': 'application/json'})
    else:
        result = api.post(path, json=body)
    assert result.status_code == 200, result.text
    assert repo.deployment_records('obs_retry')[0]['generation'] == 17


@pytest.mark.parametrize('body', [
    {'expectedGeneration': 16}, {'advanceBeyondFence': 17000001},
    {'expectedGeneration': True, 'advanceBeyondFence': 17000001},
    {'expectedGeneration': 16, 'advanceBeyondFence': False},
    {'expectedGeneration': 16, 'advanceBeyondFence': 1.5},
    {'expectedGeneration': 16, 'advanceBeyondFence': '17000001'},
    {'expectedGeneration': 16, 'advanceBeyondFence': 0},
    {'expectedGeneration': 16, 'advanceBeyondFence': 2**63},
])
def test_http_rejects_invalid_pair_before_enqueue(api, deployment, body):
    repo, before = deployment
    result = api.post('/api/v1/observability/zones/obs_retry/deployments/primary/retry', json=body)
    assert result.status_code == 422, result.text
    assert repo.deployment_records('obs_retry')[0] == before


def test_http_floor_links_audit_operation_and_double_submit_returns_412(api, deployment):
    repo, _ = deployment
    path = '/api/v1/observability/zones/obs_retry/deployments/primary/retry'
    body = {'expectedGeneration': 16, 'advanceBeyondFence': 17000001}
    first = api.post(path, json=body)
    assert first.status_code == 200, first.text
    row = repo.deployment_records('obs_retry')[0]
    assert first.headers['X-Platform-Operation-Id'] == row['job_id']
    job = repo.store.get_job(row['job_id'])
    assert job['actor_user_id'] is None and job['actor_session_id'] is None
    from platform_backend.modules.vps.service import authorize_queued_command
    authorize_queued_command(repo.store, job)  # Real control-token requests remain trusted system jobs.
    from platform_backend.modules.network.repository import audit as audit_requests
    with repo.engine.connect() as c:
        audit = c.execute(select(audit_requests).where(audit_requests.c.id == first.headers['X-Request-Id'])).mappings().one()
    assert audit['operation_id'] == row['job_id']
    assert api.post(path, json=body).status_code == 412


def test_http_audit_keeps_own_operation_when_later_deployment_read_observes_another_retry(api, deployment, monkeypatch):
    repo, _ = deployment
    service = api.app.state.observability_workloads.zones
    original = service.deployments
    receipts = {}
    def interleaved(actor, zone_id):
        current = repo.deployment_records(zone_id)[0]
        receipts['own'] = current['job_id']
        with repo.engine.begin() as c:
            c.execute(update(jobs).where(jobs.c.id == current['job_id']).values(status='failed'))
        receipts['concurrent'] = repo.retry(zone_id, 'primary', expected_generation=18,
            advance_beyond_fence=18000001)
        return original(actor, zone_id)
    monkeypatch.setattr(service, 'deployments', interleaved)
    response = api.post('/api/v1/observability/zones/obs_retry/deployments/primary/retry',
        json={'expectedGeneration': 16, 'advanceBeyondFence': 17000001})
    assert response.status_code == 200, response.text
    assert receipts['own'] != receipts['concurrent']
    assert response.json()[0]['operationId'] == receipts['concurrent']
    assert response.headers['X-Platform-Operation-Id'] == receipts['own']
    from platform_backend.modules.network.repository import audit as audit_requests
    with repo.engine.connect() as c:
        audit = c.execute(select(audit_requests).where(audit_requests.c.id == response.headers['X-Request-Id'])).mappings().one()
    assert audit['operation_id'] == receipts['own']


@pytest.mark.parametrize('actor', [
    Principal('human', True),
    Principal('service:control', False, (('platform', None, ('observability.zone.manage', 'vps.command')),)),
    Principal('human', False, (('platform', None, ('observability.zone.manage', 'vps.command')),)),
    Principal('service:control', True, session_id=''),
])
def test_untrusted_no_session_principal_never_becomes_system_job(deployment, actor):
    repo, before = deployment
    service = ZoneService(repo, None, repo.store.host, repo.store.get_job, repo.store.decrypt)
    with pytest.raises(DomainError, match='human session or trusted control service'):
        service.retry(actor, 'obs_retry', 'primary', expected_generation=16,
            advance_beyond_fence=17000001)
    assert repo.deployment_records('obs_retry')[0] == before


def test_http_human_cookie_owner_is_preserved():
    from fastapi.testclient import TestClient
    from mock.app import create_app
    from .test_zones import login
    with TestClient(create_app(delay=0)) as client:
        user = login(client, 'admin')
        repo, _ = seed_deployment(ZoneRepository(client.app.state.mock_runtime.store))
        response = client.post('/api/v1/observability/zones/obs_retry/deployments/primary/retry',
            json={'expectedGeneration': 16, 'advanceBeyondFence': 17000001})
        assert response.status_code == 200, response.text
        job = repo.store.get_job(repo.deployment_records('obs_retry')[0]['job_id'])
        assert job['actor_user_id'] == user and job['actor_session_id']


@pytest.mark.parametrize('phase', ['before-dispatch', 'after-capabilities'])
def test_floor_owner_losing_zone_manage_cannot_write_agent(deployment, monkeypatch, phase):
    import httpx
    from platform_backend.infrastructure.data.agent import AgentTasks
    from platform_backend.infrastructure.vps.client import AgentClient, agent_authority_scope
    from platform_backend.modules.identity.repository import IdentityRepository, roles
    from platform_backend.modules.vps.service import authorize_queued_command

    repo, _ = deployment
    identity = IdentityRepository(repo.engine)
    now = time.time()
    permissions = ['observability.zone.manage', 'vps.read', 'vps.command']
    with identity.transaction() as r:
        r.add('users', id='operator', name='Operator', login='operator',
            email='qa@example.invalid', status='active', is_admin=False,
            email_verified=True, created_at=now, last_seen_at=now, revision=1)
        r.add('roles', id='operator-role', key='qa-operator', name='Operator', description='',
            permissions=json.dumps(permissions), scope_types='["platform"]', built_in=False)
        r.add('memberships', id='operator-member', user_id='operator', role_id='operator-role',
            scope_type='platform', project_id='', status='active', created_at=now, revision=1)
        r.add('sessions', id='operator-session', user_id='operator', token_hash='qa-cookie-hash',
            csrf='qa-csrf', created_at=now, expires_at=now+3600, last_seen_at=now, revoked=False)
    actor = Principal('operator', False, (('platform', None, tuple(permissions)),), session_id='operator-session')
    repo.retry('obs_retry', 'primary', expected_generation=16, advance_beyond_fence=17000001, actor=actor)
    job = repo.store.get_job(repo.deployment_records('obs_retry')[0]['job_id'])
    authorize_queued_command(repo.store, job)

    def revoke():
        with repo.engine.begin() as c:
            c.execute(update(roles).where(roles.c.id == 'operator-role').values(
                permissions='["vps.read","vps.command"]'))
        current = identity.principal('operator')
        assert current.allows('vps.read') and current.allows('vps.command')
        assert not current.allows('observability.zone.manage')

    calls = []
    def remote(request):
        calls.append((request.method, request.url.path))
        assert request.method == 'GET' and request.url.path == '/v1/data/capabilities'
        revoke()
        return httpx.Response(200, json={'version': 1, 'features': ['bundle-group-writable-directories']})
    client = AgentClient('http://agent', 'qa-only-agent-token')
    client.client.close()
    client.client = httpx.Client(transport=httpx.MockTransport(remote))
    tasks = AgentTasks(repo.store)
    monkeypatch.setattr(tasks, 'client', lambda _: client)
    if phase == 'before-dispatch':
        revoke()
    try:
        with agent_authority_scope(lambda: authorize_queued_command(repo.store, job)):
            with pytest.raises(DomainError, match='observability.zone.manage'):
                tasks.call(SimpleNamespace(instanceId='obs_retry-primary', vpsId='vps_one'), 'apply', {},
                    SimpleNamespace(job={**job, 'generation': 18, 'fence': 1}, check=lambda: None),
                    'apply-observability', feature='bundle-group-writable-directories')
        assert calls == ([] if phase == 'before-dispatch' else [('GET', '/v1/data/capabilities')])
    finally:
        client.close()


@pytest.fixture
def postgres_deployment(store):
    raw = os.environ.get('PLATFORM_TEST_POSTGRES_URL')
    if not raw:
        pytest.skip('Set PLATFORM_TEST_POSTGRES_URL for disposable local PostgreSQL acceptance')
    url = make_url(raw)
    if url.host not in ('127.0.0.1', 'localhost', '::1') or url.query:
        pytest.fail('Generation QA only accepts an explicit loopback endpoint without libpq overrides')
    schema = 'obs_retry_' + uuid4().hex
    admin = create_engine(url)
    engines = []
    try:
        with admin.begin() as c:
            c.exec_driver_sql('CREATE SCHEMA ' + schema)
        scoped = url.update_query_dict({'options': '-csearch_path=' + schema})
        for _ in range(2):
            engines.append(create_engine(scoped, pool_size=1, max_overflow=0, pool_timeout=.1))
        from platform_backend.modules.observability.repository import zones, collectors
        from platform_backend.modules.vps.repository import hosts
        with engines[0].begin() as c:
            for table in (hosts, jobs, zones, deployments, collectors):
                table.create(c)
        repositories = []
        for engine in engines:
            isolated = copy(store)
            isolated.engine = engine
            repositories.append(ZoneRepository(isolated))
        seed_deployment(repositories[0])
        yield repositories
        assert all(engine.pool.checkedout() == 0 for engine in engines)
    finally:
        for engine in engines:
            engine.dispose()
        with admin.begin() as c:
            c.exec_driver_sql('DROP SCHEMA IF EXISTS ' + schema + ' CASCADE')
        admin.dispose()


def test_postgres_two_api_pools_cas_serializes_without_second_checkout(postgres_deployment):
    repositories = postgres_deployment
    barrier = Barrier(2)
    def submit(repo):
        barrier.wait()
        try:
            retry(repo)
            return 'accepted'
        except DomainError as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, repositories)) == ['accepted', 'revision_mismatch']
    assert repositories[0].deployment_records('obs_retry')[0]['generation'] == 18
    with repositories[0].engine.connect() as c:
        assert len(list(c.scalars(select(jobs.c.id)))) == 2


def test_postgres_representable_max_generation_and_overflow_rollback(postgres_deployment):
    repo = postgres_deployment[0]
    before = repo.deployment_records('obs_retry')[0]
    with pytest.raises(DomainError, match='exhausted'):
        repo.retry('obs_retry', 'primary', expected_generation=16,
            advance_beyond_fence=2**63 - 1, actor=ADMIN)
    assert repo.deployment_records('obs_retry')[0] == before
    repo.retry('obs_retry', 'primary', expected_generation=16,
        advance_beyond_fence=(2**31 - 1) * 1000000 - 1, actor=ADMIN)
    assert repo.deployment_records('obs_retry')[0]['generation'] == 2**31 - 1



def test_http_current_generation_can_be_used_for_floor_retry(api, deployment):
    repo, _ = deployment
    path = '/api/v1/observability/zones/obs_retry/deployments'
    current = api.get(path)
    assert current.status_code == 200, current.text
    primary = next(item for item in current.json() if item['site'] == 'primary')
    assert primary['generation'] == 16
    response = api.post(path + '/primary/retry', json={
        'expectedGeneration': primary['generation'], 'advanceBeyondFence': 17000001})
    assert response.status_code == 200, response.text
    updated = next(item for item in response.json() if item['site'] == 'primary')
    assert updated['generation'] == 18
    assert response.headers['X-Platform-Operation-Id'] == updated['operationId']
    assert updated['operationId'] == repo.deployment_records('obs_retry')[0]['job_id']
    after = api.get(path)
    assert after.status_code == 200, after.text
    assert next(item for item in after.json() if item['site'] == 'primary')['generation'] == 18


def test_legacy_zone_deployment_without_generation_still_parses():
    legacy = dict(site='primary', vpsId='vps_legacy', operationId='ctrl_op_legacy', status='queued')
    assert ZoneDeployment.model_validate(legacy).generation is None
