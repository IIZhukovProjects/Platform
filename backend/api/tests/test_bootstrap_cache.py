"""HTTP authentication/audit/CSRF boundaries remain live with shared snapshots."""

import time
import json
import math
import os
import statistics
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, update

from platform_backend.app import create_app
from platform_backend.api.tests.support import store
from platform_backend.modules.identity.passwords import token_hash
from platform_backend.modules.identity.repository import memberships, roles, sessions, users
from platform_backend.modules.identity.security_cache import IdentitySnapshotCache
from platform_backend.modules.identity.tests.test_security_cache import MemoryCache
from platform_backend.infrastructure.cache import RedisCache
from platform_backend.infrastructure.tests.test_native_data import redis_service
from platform_backend.modules.vps.repository import Store
from platform_backend.settings import Settings


def test_two_http_apis_keep_acl_csrf_revocation_and_audit_live(store):
    first, second = create_app(store), create_app(store)
    cache, sealer = MemoryCache(), Fernet(Fernet.generate_key())
    for app in (first, second):
        app.state.identity.sessions.security_cache = IdentitySnapshotCache(cache, sealer)
    repo = first.state.identity.repository
    now = time.time()
    with repo.transaction() as r:
        r.add('users', id='cache_member', name='Member', login='cache_member',
            email='cache_member@example.invalid', status='active', is_admin=False,
            email_verified=True, created_at=now, last_seen_at=now, revision=1)
        r.add('memberships', id='cache_membership', user_id='cache_member',
            role_id='role_vps_read', scope_type='platform', project_id='',
            status='active', created_at=now, revision=1)
        r.add('sessions', id='cache_session', user_id='cache_member',
            token_hash=token_hash('http-test-cookie'), csrf='http-test-csrf',
            created_at=now, expires_at=now+3600, last_seen_at=now, revoked=False)
    with TestClient(first) as a, TestClient(second) as b:
        for client in (a, b):
            client.cookies.set('platform_session', 'http-test-cookie')
        assert a.get('/api/v1/bootstrap').status_code == 200
        response = b.get('/api/v1/bootstrap')
        assert response.status_code == 200
        assert response.headers['cache-control'] == 'no-store'
        assert response.headers['x-request-id']
        assert 'vps.read' in response.json()['session']['permissions']
        with store.engine.begin() as c:
            c.execute(update(memberships).where(memberships.c.id == 'cache_membership').values(status='revoked'))
            c.execute(update(users).where(users.c.id == 'cache_member').values(name='Fresh'))
            c.execute(update(sessions).where(sessions.c.id == 'cache_session').values(csrf='rotated-csrf'))
        response = a.get('/api/v1/bootstrap')
        assert response.json()['session']['permissions'] == []
        assert response.json()['user']['name'] == 'Fresh'
        assert response.json()['session']['csrfToken'] == 'rotated-csrf'
        assert b.delete('/api/v1/session', headers={'X-CSRF-Token': 'http-test-csrf'}).status_code == 403
        cache.unavailable = True
        assert b.get('/api/v1/bootstrap').status_code == 200
        assert b.delete('/api/v1/session', headers={'X-CSRF-Token': 'rotated-csrf'}).status_code == 204
        assert a.get('/api/v1/bootstrap').status_code == 401
        a.cookies.clear()
        missing = a.get('/api/v1/bootstrap')
        assert missing.status_code == 401 and missing.headers['x-request-id']


def test_ordinary_get_shared_projection_keeps_live_acl_and_session_security(store):
    apps = [create_app(store), create_app(store)]
    cache, sealer = MemoryCache(), Fernet(Fernet.generate_key())
    for app in apps:
        app.state.identity.sessions.security_cache = IdentitySnapshotCache(cache, sealer)
    repo = apps[0].state.identity.repository
    now = time.time()
    with repo.transaction() as r:
        r.add('users', id='ordinary', name='Ordinary', login='ordinary',
            email='ordinary@example.invalid', status='active', is_admin=False,
            email_verified=True, created_at=now, last_seen_at=now, revision=1)
        r.add('roles', id='ordinary_role', key='ordinary_reader', name='Reader',
            description='', permissions='["vps.read"]', scope_types='["platform"]', built_in=False)
        r.add('memberships', id='ordinary_membership', user_id='ordinary',
            role_id='ordinary_role', scope_type='platform', project_id='',
            status='active', created_at=now, revision=1)
        r.add('sessions', id='ordinary_session', user_id='ordinary',
            token_hash=token_hash('qa-only-ordinary-cookie'), csrf='qa-only-csrf',
            created_at=now, expires_at=now+3600, last_seen_at=now, revoked=False)
    with TestClient(apps[0]) as first, TestClient(apps[1]) as second:
        for client in (first, second):
            client.cookies.set('platform_session', 'qa-only-ordinary-cookie')
        assert first.get('/api/v1/vps').status_code == 200  # Ordinary auth fills shared entry.
        with _queries([store.engine]) as statements:
            response = second.get('/api/v1/vps')
        assert response.status_code == 200 and _identity_selects(statements) == 1
        assert response.headers['x-request-id']
        with store.engine.begin() as c:
            c.execute(update(roles).where(roles.c.id == 'ordinary_role').values(permissions='[]'))
        assert second.get('/api/v1/vps').status_code == 403
        with store.engine.begin() as c:
            c.execute(update(roles).where(roles.c.id == 'ordinary_role').values(permissions='["vps.read"]'))
        assert second.get('/api/v1/vps').status_code == 200
        for target, changes, restore in (
            (sessions, {'revoked': True}, {'revoked': False}),
            (users, {'status': 'disabled'}, {'status': 'active'}),
            (sessions, {'expires_at': 1}, {'expires_at': now+3600}),
            (sessions, {'last_seen_at': 1}, {'last_seen_at': now}),
        ):
            condition = target.c.id == ('ordinary' if target is users else 'ordinary_session')
            with store.engine.begin() as c:
                c.execute(update(target).where(condition).values(**changes))
            assert second.get('/api/v1/vps').status_code == 401
            with store.engine.begin() as c:
                c.execute(update(target).where(condition).values(**restore))
            assert first.get('/api/v1/vps').status_code == 200
        cache.unavailable = True
        assert second.get('/api/v1/vps').status_code == 200
        with store.engine.begin() as c:
            c.execute(update(roles).where(roles.c.id == 'ordinary_role').values(permissions='[]'))
        assert second.get('/api/v1/vps').status_code == 403


@contextmanager
def _queries(engines):
    statements = []
    def counted(connection, cursor, statement, params, context, many):
        statements.append(statement)
    for engine in engines:
        event.listen(engine, 'before_cursor_execute', counted)
    try:
        yield statements
    finally:
        for engine in engines:
            event.remove(engine, 'before_cursor_execute', counted)


def _identity_selects(statements):
    return sum(s.lstrip().upper().startswith('SELECT') and any(
        table in s for table in ('identity_sessions', 'identity_memberships', 'identity_roles'))
        for s in statements)


def _benchmark(operation, engines, samples=100):
    durations, statements_per_call, identity_per_call = [], [], []
    for i in range(samples):
        with _queries(engines) as statements:
            start = time.perf_counter()
            result = operation(i)
            durations.append((time.perf_counter()-start)*1000)
        if hasattr(result, 'status_code'):
            assert result.status_code == 200
        statements_per_call.append(len(statements))
        identity_per_call.append(_identity_selects(statements))
    ordered = sorted(durations)
    return dict(samples=samples, p50_ms=round(statistics.median(durations), 3),
        p95_ms=round(ordered[math.ceil(samples*.95)-1], 3),
        min_ms=round(min(durations), 3), max_ms=round(max(durations), 3),
        identity_selects_per_call=dict(Counter(identity_per_call)),
        total_statements_per_call=dict(Counter(statements_per_call)))


def test_real_redis_two_independent_pg_apis_acceptance_and_latency(tmp_path, redis_service):
    """Two independent pools/apps, actual Redis ACL and disposable PG17 only.

    Set PLATFORM_CACHE_QA_REPORT to persist non-sensitive latency/query counts.
    No production session or credential is required or loaded by this test.
    """
    url = os.environ.get('PLATFORM_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('Set PLATFORM_TEST_POSTGRES_URL for isolated PG/Redis acceptance')
    port, _, redis_admin = redis_service
    admin = create_engine(url)
    assert admin.url.host in ('127.0.0.1', '::1'), 'Acceptance requires disposable localhost PostgreSQL'
    # libpq query parameters can override URL.host/port (or load a service
    # profile). This local acceptance runner intentionally permits none.
    assert not admin.url.query, 'Acceptance does not permit libpq connection overrides'
    schema = 'bootstrap_acceptance_' + uuid4().hex
    with admin.begin() as c:
        postgres_version = c.exec_driver_sql('SHOW server_version').scalar_one()
        assert postgres_version.startswith('17.'), 'Acceptance requires PostgreSQL 17'
        c.exec_driver_sql('CREATE SCHEMA ' + schema)
    scoped = admin.url.update_query_dict({'options': '-csearch_path=' + schema})
    password = uuid4().hex
    redis_admin.execute_command('ACL', 'SETUSER', 'bootstrap-cache-qa', 'reset', 'on',
        '>' + password, '~platform-cache:*', '+get', '+set', '+del', '+ping',
        '+client|setinfo', '+client|setname')
    credentials = tmp_path / 'cache-private.json'
    credentials.write_text(json.dumps(dict(host='127.0.0.1', port=port,
        user='bootstrap-cache-qa', password=password, namespace='platform-cache')))
    credentials.chmod(0o600)
    encryption_key = Fernet.generate_key().decode()
    config = Settings(database_url=scoped.render_as_string(hide_password=False),
        state_dir=tmp_path / 'state', encryption_key=encryption_key,
        public_url='https://bootstrap-cache-qa.invalid', cache_enabled=True,
        cache_credentials_file=str(credentials), data_allowed_networks='127.0.0.0/8',
        secure_cookies=False)
    stores, apps = [], []
    report = dict(scope='Disposable local PG17 and Redis; excludes production/network/TLS',
                  postgres_version=postgres_version,
                  redis_version=redis_admin.info('server')['redis_version'],
                  independent_api_instances=2, pool_size=1, max_overflow=0,
                  samples_per_mode=100, checks={})
    try:
        for index in range(2):
            database = Store(config=replace(config, state_dir=tmp_path / ('state-' + str(index))))
            database.engine.dispose()
            database.engine = create_engine(scoped, pool_size=1, max_overflow=0, pool_timeout=.1)
            stores.append(database)
            apps.append(create_app(database, settings=config))
        assert all(isinstance(app.state.cache, RedisCache) for app in apps)
        assert apps[0].state.cache._client.connection_pool is not apps[1].state.cache._client.connection_pool
        repo = apps[0].state.identity.repository
        now = time.time()
        with repo.transaction() as r:
            r.add('users', id='qa', name='QA', email='qa@example.invalid', login='qa',
                status='active', is_admin=False, email_verified=True,
                created_at=now, last_seen_at=now, revision=1)
            r.add('roles', id='qa_role', key='qa_reader', name='QA Reader', description='',
                permissions='["vps.read"]', scope_types='["platform"]', built_in=False)
            r.add('memberships', id='qa_membership', user_id='qa', role_id='qa_role',
                scope_type='platform', project_id='', status='active', created_at=now, revision=1)
            r.add('sessions', id='qa_session', user_id='qa', token_hash=token_hash('qa-only-http-token'),
                csrf='qa-only-csrf', created_at=now, expires_at=now+3600, last_seen_at=now, revoked=False)
        engines = [database.engine for database in stores]
        auth = [app.state.identity.sessions for app in apps]
        caches = [item.security_cache for item in auth]
        with TestClient(apps[0]) as first, TestClient(apps[1]) as second:
            clients = [first, second]
            for client in clients:
                client.cookies.set('platform_session', 'qa-only-http-token')
            # Fill with API A; API B must consume the exact shared entry using
            # its separate Redis connection pool and separate PostgreSQL pool.
            assert first.get('/api/v1/bootstrap').status_code == 200
            redis_hits = redis_admin.info('stats')['keyspace_hits']
            with _queries(engines) as statements:
                hit = second.get('/api/v1/bootstrap')
            assert hit.status_code == 200 and 'vps.read' in hit.json()['session']['permissions']
            assert _identity_selects(statements) == 1
            assert redis_admin.info('stats')['keyspace_hits'] > redis_hits
            report['checks']['cross_instance_redis_hit_one_identity_select'] = True
            with _queries(engines) as statements:
                ordinary = second.get('/api/v1/vps')
            assert ordinary.status_code == 200 and _identity_selects(statements) == 1
            report['checks']['ordinary_get_shared_redis_hit_one_identity_select'] = True

            # Compare the same two APIs and PG dataset, with and without their
            # optional cache; retain the normal HTTP audit writes in both modes.
            for item in auth:
                item.security_cache = None
            report['view_no_cache'] = _benchmark(
                lambda i: auth[i % 2].view('qa-only-http-token'), engines)
            report['ordinary_auth_no_cache'] = _benchmark(
                lambda i: auth[i % 2].authenticate('qa-only-http-token'), engines)
            report['http_bootstrap_no_cache'] = _benchmark(
                lambda i: clients[i % 2].get('/api/v1/bootstrap'), engines)
            for item, cache in zip(auth, caches):
                item.security_cache = cache
                item.view('qa-only-http-token')
            report['view_shared_warm'] = _benchmark(
                lambda i: auth[i % 2].view('qa-only-http-token'), engines)
            report['ordinary_auth_shared_warm'] = _benchmark(
                lambda i: auth[i % 2].authenticate('qa-only-http-token'), engines)
            report['http_bootstrap_shared_warm'] = _benchmark(
                lambda i: clients[i % 2].get('/api/v1/bootstrap'), engines)
            assert report['view_no_cache']['identity_selects_per_call'] == {3: 100}
            assert report['view_shared_warm']['identity_selects_per_call'] == {1: 100}
            assert report['ordinary_auth_no_cache']['identity_selects_per_call'] == {2: 100}
            assert report['ordinary_auth_shared_warm']['identity_selects_per_call'] == {1: 100}

            with stores[0].engine.begin() as c:
                from platform_backend.modules.identity.repository import roles
                c.execute(update(roles).where(roles.c.id == 'qa_role').values(permissions='["project.read"]'))
            updated = second.get('/api/v1/bootstrap')
            assert updated.status_code == 200
            assert 'vps.read' not in updated.json()['session']['permissions']
            assert 'project.read' in updated.json()['session']['permissions']
            assert second.get('/api/v1/vps').status_code == 403
            report['checks']['cross_instance_direct_sql_acl_invalidation'] = True
            report['checks']['ordinary_get_cross_instance_acl_invalidation'] = True
            for target, changes, restore, check in (
                (sessions, {'revoked': True}, {'revoked': False}, 'live_revoke'),
                (users, {'status': 'disabled'}, {'status': 'active'}, 'live_user_block'),
                (sessions, {'expires_at': 1}, {'expires_at': now+3600}, 'live_expiry'),
                (sessions, {'last_seen_at': 1}, {'last_seen_at': now}, 'live_idle_expiry'),
            ):
                assert first.get('/api/v1/bootstrap').status_code == 200
                condition = target.c.id == ('qa' if target is users else 'qa_session')
                with stores[0].engine.begin() as c:
                    c.execute(update(target).where(condition).values(**changes))
                assert second.get('/api/v1/bootstrap').status_code == 401
                assert second.get('/api/v1/me/sessions').status_code == 401
                with stores[0].engine.begin() as c:
                    c.execute(update(target).where(condition).values(**restore))
                assert second.get('/api/v1/bootstrap').status_code == 200
                assert second.get('/api/v1/me/sessions').status_code == 200
                report['checks'][check] = True
            # Stop the actual owned Redis server; adapter errors must become
            # DB reads and successful JSON, with authoritative ACL preserved.
            redis_admin.shutdown(nosave=True)
            outage = []
            for client in clients:
                start = time.perf_counter()
                response = client.get('/api/v1/bootstrap')
                outage.append(round((time.perf_counter()-start)*1000, 3))
                assert response.status_code == 200
                assert 'project.read' in response.json()['session']['permissions']
                assert 'vps.read' not in response.json()['session']['permissions']
                assert client.get('/api/v1/me/sessions').status_code == 200
                assert client.get('/api/v1/vps').status_code == 403
            report['checks']['real_redis_shutdown_db_fallback_both_apis'] = True
            report['checks']['ordinary_get_redis_shutdown_db_fallback_both_apis'] = True
            report['redis_down_http_ms'] = outage
            assert all(engine.pool.checkedout() == 0 for engine in engines)
            report['checks']['all_pg_checkouts_released'] = True
        report['result'] = 'passed'
        destination = os.environ.get('PLATFORM_CACHE_QA_REPORT')
        if destination:
            Path(destination).write_text(json.dumps(report, indent=2) + '\n')
    finally:
        for app in apps:
            app.state.cache.close()
        for database in stores:
            database.engine.dispose()
        with admin.begin() as c:
            c.exec_driver_sql('DROP SCHEMA ' + schema + ' CASCADE')
        admin.dispose()
