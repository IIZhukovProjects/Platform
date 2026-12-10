"""Real PostgreSQL concurrency for live identity reads and activity updates."""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, update

from platform_backend.modules.identity.passwords import token_hash
from platform_backend.modules.identity.repository import (
    IdentityRepository, users, roles, memberships, sessions,
)
from platform_backend.modules.identity.sessions import Sessions


@pytest.fixture
def pg_identity():
    url = os.environ.get('PLATFORM_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('Set PLATFORM_TEST_POSTGRES_URL for isolated PostgreSQL identity checks')
    admin = create_engine(url)
    schema = 'identity_reads_' + uuid4().hex
    with admin.begin() as c:
        c.exec_driver_sql('CREATE SCHEMA ' + schema)
    scoped = admin.url.update_query_dict({'options':'-csearch_path='+schema})
    engine = create_engine(scoped, pool_size=1, max_overflow=0, pool_timeout=.1)
    writer = create_engine(scoped)
    repo = IdentityRepository(engine)
    try:
        with engine.begin() as c:
            for table in (users, roles, memberships, sessions):
                table.create(c)
        now = time.time()
        with repo.transaction() as records:
            records.add('users', id='member', name='Member', login='member', email='member@example.invalid',
                status='active', is_admin=False, email_verified=True, created_at=now, last_seen_at=now-90, revision=1)
            records.add('roles', id='role', key='reader', name='Reader', description='',
                permissions='["vps.read"]', scope_types='["platform"]', built_in=False)
            records.add('memberships', id='membership', user_id='member', role_id='role',
                scope_type='platform', project_id='', status='active', created_at=now, revision=1)
            records.add('sessions', id='session', user_id='member', token_hash=token_hash('qa-session-only'),
                csrf='qa-csrf-only', created_at=now-120, expires_at=now+3600, last_seen_at=now-90, revoked=False)
        yield repo, Sessions(repo, SimpleNamespace(session_idle_seconds=3600)), writer
    finally:
        engine.dispose()
        writer.dispose()
        with admin.begin() as c:
            c.exec_driver_sql('DROP SCHEMA ' + schema + ' CASCADE')
        admin.dispose()


def test_aged_cookie_auth_does_not_queue_behind_global_identity_writer(pg_identity):
    repo, auth, writer = pg_identity
    before = repo.one('sessions', id='session')['last_seen_at']
    with ThreadPoolExecutor(max_workers=1) as pool, writer.begin() as owner:
        owner.exec_driver_sql('SELECT pg_advisory_xact_lock(721410)')
        pending = pool.submit(auth.authenticate, 'qa-session-only')
        try:
            assert pending.result(2).allows('vps.read')
        finally:
            owner.rollback()
    assert repo.one('sessions', id='session')['last_seen_at'] > before
    assert repo.engine.pool.checkedout() == 0


def test_concurrent_activity_uses_one_winner_and_keeps_user_and_session_monotonic(pg_identity):
    repo, _, writer = pg_identity
    # Separate repositories represent two API replicas reading the same snapshot.
    replica = IdentityRepository(writer)
    observed = repo.one('sessions', id='session')
    now = time.time()
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(r.touch_session, observed, 'member', stamp, 3600)
                   for r, stamp in ((repo, now), (replica, now+1))]
        results = [f.result(3) for f in pending]
    assert sum(results) == 1
    expected = now if results[0] else now+1
    assert repo.one('sessions', id='session')['last_seen_at'] == expected
    assert repo.one('users', id='member')['last_seen_at'] == expected
    current = repo.one('sessions', id='session')
    assert not repo.touch_session(current, 'member', expected-1, 3600)
    assert repo.one('sessions', id='session')['last_seen_at'] == expected


def test_activity_waiting_for_account_disable_does_not_resurrect_session(pg_identity):
    repo, auth, writer = pg_identity
    observed = repo.one('sessions', id='session')
    with ThreadPoolExecutor(max_workers=1) as pool, writer.begin() as owner:
        owner.execute(update(users).where(users.c.id == 'member').values(status='disabled'))
        owner.execute(update(sessions).where(sessions.c.id == 'session').values(revoked=True))
        pending = pool.submit(repo.touch_session, observed, 'member', time.time(), 3600)
        owner.commit()
        assert pending.result(3) is False
    current = repo.one('sessions', id='session')
    assert current['revoked'] and current['last_seen_at'] == observed['last_seen_at']
    assert repo.engine.pool.checkedout() == 0
