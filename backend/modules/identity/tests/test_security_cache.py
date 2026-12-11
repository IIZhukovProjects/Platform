"""Security projections across replicas, direct SQL and disposable KV state."""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, delete, event, insert, select, update

from platform_backend.common.cache import CacheUnavailable
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.passwords import token_hash
from platform_backend.modules.identity.repository import (
    TABLES, IdentityRepository, Records, security_state, users, roles,
    memberships, sessions, invitations,
)
from platform_backend.modules.identity.security_cache import (
    IdentitySnapshotCache, install_security_epoch,
)
from platform_backend.modules.identity.sessions import Sessions
from platform_backend.modules.vps.repository import settings


class MemoryCache:
    def __init__(self):
        self.values = {}
        self.unavailable = False
        self.before_get = None
        self.before_set = None

    def get(self, key):
        if self.unavailable:
            raise CacheUnavailable('isolated test failure')
        if self.before_get:
            self.before_get(key)
        return self.values.get(key)

    def set(self, key, value, ttl_seconds):
        if self.unavailable:
            raise CacheUnavailable('isolated test failure')
        if self.before_set:
            self.before_set(key, value)
        self.values[key] = value


@pytest.fixture(params=['sqlite', 'postgresql'])
def identity_cache(request, tmp_path):
    admin = None
    schema = None
    if request.param == 'postgresql':
        url = os.environ.get('PLATFORM_TEST_POSTGRES_URL')
        if not url:
            pytest.skip('Set PLATFORM_TEST_POSTGRES_URL for isolated PostgreSQL cache checks')
        admin = create_engine(url)
        schema = 'identity_cache_' + uuid4().hex
        with admin.begin() as c:
            c.exec_driver_sql('CREATE SCHEMA ' + schema)
        url = admin.url.update_query_dict({'options': '-csearch_path=' + schema})
        engine = create_engine(url, pool_size=1, max_overflow=0, pool_timeout=.1)
        writer = create_engine(url, pool_size=1, max_overflow=0, pool_timeout=.1)
    else:
        url = 'sqlite:///' + str(tmp_path / 'cache.db')
        engine = create_engine(url, pool_size=1, max_overflow=0, pool_timeout=.1)
        writer = create_engine(url, pool_size=1, max_overflow=0, pool_timeout=.1)
    try:
        with engine.begin() as c:
            if request.param == 'sqlite':
                c.exec_driver_sql('PRAGMA journal_mode=WAL')
            for table in TABLES.values():
                table.create(c)
            settings.create(c)
            install_security_epoch(c)
        repo = IdentityRepository(engine)
        now = time.time()
        with repo.transaction() as r:
            r.add('users', id='member', name='Member', login='member',
                email='member@example.invalid', status='active', is_admin=False,
                email_verified=True, created_at=now, last_seen_at=now, revision=1)
            r.add('roles', id='role', key='reader', name='Reader', description='',
                permissions='["vps.read"]', scope_types='["platform"]', built_in=False)
            r.add('memberships', id='membership', user_id='member', role_id='role',
                scope_type='platform', project_id='', status='active', created_at=now, revision=1)
            r.add('sessions', id='session', user_id='member', token_hash=token_hash('qa-only-cookie'),
                csrf='qa-only-csrf', created_at=now-120, expires_at=now+3600,
                last_seen_at=now, revoked=False)
            r.add('invitations', id='invitation', user_id='member', token_hash='qa-invite-hash',
                email='member@example.invalid', delivery='link', purpose='reset', grants='[]',
                created_by='member', created_at=now, expires_at=now+3600, revoked=False)
            r.connection.execute(insert(settings).values(key='public_url', value='https://example.invalid'))
        cache = MemoryCache()
        sealer = Fernet(Fernet.generate_key())
        manager = IdentitySnapshotCache(cache, sealer)
        config = SimpleNamespace(session_idle_seconds=3600)
        yield SimpleNamespace(repo=repo, writer=writer, cache=cache, manager=manager,
            auth=Sessions(repo, config, manager), sealer=sealer,
            replica=Sessions(IdentityRepository(writer), config,
                IdentitySnapshotCache(cache, sealer)),
            version=lambda: _version(engine))
    finally:
        engine.dispose()
        writer.dispose()
        if admin:
            with admin.begin() as c:
                c.exec_driver_sql('DROP SCHEMA ' + schema + ' CASCADE')
            admin.dispose()


def _version(engine):
    with engine.connect() as c:
        return tuple(c.execute(select(security_state.c.namespace, security_state.c.epoch,
            security_state.c.generation)).one())


def test_hit_is_one_live_sql_and_has_fresh_user_and_session(identity_cache):
    env = identity_cache
    before = env.auth.view('qa-only-cookie')
    statements = []
    def counted(c, cursor, statement, params, context, many):
        statements.append(statement)
    event.listen(env.repo.engine, 'before_cursor_execute', counted)
    try:
        after = env.auth.view('qa-only-cookie')
    finally:
        event.remove(env.repo.engine, 'before_cursor_execute', counted)
    assert before == after
    assert len(statements) == 1 and statements[0].lstrip().upper().startswith('SELECT')
    assert env.repo.engine.pool.checkedout() == 0
    assert env.cache.values
    plaintext = env.sealer.decrypt(next(iter(env.cache.values.values())))
    assert b'qa-only-cookie' not in plaintext and b'qa-only-csrf' not in plaintext
    assert b'member@example.invalid' not in plaintext
    with env.writer.begin() as c:
        c.execute(update(users).values(name='Changed'))
        c.execute(update(sessions).values(csrf='rotated-csrf'))
    result = env.replica.view('qa-only-cookie')
    assert result['user']['name'] == 'Changed'
    assert result['session']['csrfToken'] == 'rotated-csrf'


@pytest.mark.parametrize('user_admin', [False, True])
def test_ordinary_auth_snapshot_matches_live_join_for_mixed_scopes_and_inactive_grants(identity_cache, user_admin):
    env = identity_cache
    with env.repo.transaction() as r:
        r.change('users', 'member', is_admin=user_admin)
        for identity, key, permissions in (
            ('project_role', 'project_reader', '["project.read","observability.read"]'),
            ('manager_role', 'invitation_manager', '["identity.invitations.manage"]'),
            ('inactive_admin', 'administrator', '["*"]'),
        ):
            r.add('roles', id=identity, key=key, name=key, description='',
                permissions=permissions, scope_types='["platform","project"]', built_in=False)
        for identity, role, scope, project, status in (
            ('a_project', 'project_role', 'project', 'one', 'active'),
            ('b_revoked_project', 'project_role', 'project', 'two', 'revoked'),
            ('c_manager', 'manager_role', 'platform', '', 'active'),
            ('d_inactive_admin', 'inactive_admin', 'platform', '', 'disabled'),
        ):
            r.add('memberships', id=identity, user_id='member', role_id=role,
                scope_type=scope, project_id=project, status=status,
                created_at=time.time(), revision=1)
    live = Sessions(env.repo, env.auth.settings).authenticate('qa-only-cookie')
    assert env.auth.authenticate('qa-only-cookie') == live  # Fill from ordinary request.
    statements = []
    def counted(c, cursor, statement, params, context, many):
        statements.append(statement)
    event.listen(env.writer, 'before_cursor_execute', counted)
    try:
        cached = env.replica.authenticate('qa-only-cookie')
    finally:
        event.remove(env.writer, 'before_cursor_execute', counted)
    assert cached == live
    assert len(statements) == 1 and statements[0].lstrip().upper().startswith('SELECT')
    assert cached.admin is user_admin
    assert cached.allows('project.read', ['one'])
    assert cached.allows('identity.invitations.read')  # READ_MANAGERS parity.
    if not user_admin:
        assert not cached.allows('project.read', ['two'])
        assert not cached.allows('identity.users.manage')
    assert cached.csrf == 'qa-only-csrf' and cached.session_id == 'session'
    # Bootstrap uses the same protected entry written by authenticate().
    assert env.replica.bootstrap('qa-only-cookie')[0] == cached
    assert env.repo.engine.pool.checkedout() == env.writer.pool.checkedout() == 0


@pytest.mark.parametrize('table,changes', [
    (users, {'is_admin': True}), (users, {'status': 'disabled'}),
    (users, {'password_hash': 'changed'}), (users, {'revision': 2}),
    (roles, {'permissions': '["project.read"]'}),
    (roles, {'key': 'administrator'}), (roles, {'description': 'Changed'}),
    (memberships, {'status': 'revoked'}), (memberships, {'project_id': 'project'}),
    (sessions, {'revoked': True}), (sessions, {'expires_at': 1}),
    (sessions, {'token_hash': 'changed'}), (sessions, {'csrf': 'changed'}),
    (invitations, {'revoked': True}), (settings, {'value': 'changed'}),
])
def test_direct_sql_meaningful_updates_change_epoch(identity_cache, table, changes):
    env = identity_cache
    before = env.version()
    with env.writer.begin() as c:
        c.execute(update(table).values(**changes))
    assert env.version()[0] == before[0]
    assert env.version()[1] > before[1]


@pytest.mark.parametrize('table', [users, roles, memberships, sessions, invitations, settings])
def test_direct_sql_insert_delete_and_rollback(identity_cache, table):
    env = identity_cache
    before = env.version()
    with env.writer.begin() as c:
        row = dict(c.execute(select(table)).mappings().one())
        if table is settings:
            row['key'] = 'another'
            condition = settings.c.key == 'another'
        else:
            row['id'] = 'another'
            condition = table.c.id == 'another'
            for field in ('email', 'login', 'token_hash', 'key', 'project_id'):
                if field in row and row[field] is not None:
                    row[field] = 'another'
        c.execute(insert(table).values(**row))
    after_insert = env.version()
    assert after_insert[1] > before[1]
    with env.writer.connect() as c:
        c.execute(delete(table).where(condition))
        c.rollback()
    assert env.version() == after_insert
    with env.writer.begin() as c:
        c.execute(delete(table).where(condition))
    assert env.version()[1] > after_insert[1]


def test_activity_and_noop_updates_do_not_invalidate(identity_cache):
    env = identity_cache
    env.auth.view('qa-only-cookie')
    before = env.version()
    with env.writer.begin() as c:
        c.execute(update(users).values(last_seen_at=time.time()))
        c.execute(update(sessions).values(last_seen_at=time.time()))
        c.execute(update(roles).values(name='Reader'))
    assert env.version() == before
    assert env.auth.view('qa-only-cookie')['user']['lastSeenAt']


@pytest.mark.parametrize('target,changes', [
    (sessions, {'revoked': True}), (sessions, {'expires_at': 1}),
    (sessions, {'last_seen_at': 1}), (users, {'status': 'disabled'}),
])
@pytest.mark.parametrize('method', ['view', 'authenticate'])
def test_warm_cache_cannot_bypass_revocation_expiry_idle_or_disable(identity_cache, target, changes, method):
    env = identity_cache
    getattr(env.auth, method)('qa-only-cookie')
    with env.writer.begin() as c:
        c.execute(update(target).values(**changes))
    with pytest.raises(DomainError) as error:
        getattr(env.replica, method)('qa-only-cookie')
    assert error.value.code == 'unauthenticated'


def test_direct_sql_acl_revocation_reaches_other_api(identity_cache):
    env = identity_cache
    assert env.auth.bootstrap('qa-only-cookie')[0].allows('vps.read')
    with env.writer.begin() as c:
        c.execute(delete(memberships))
    principal, result = env.replica.bootstrap('qa-only-cookie')
    assert not principal.allows('vps.read')
    assert result['memberships'] == []


def test_restored_counter_never_reuses_cache_generation_from_abandoned_history(identity_cache):
    env = identity_cache
    with env.writer.connect() as c:
        backup_state = dict(c.execute(select(security_state)).mappings().one())
    with env.writer.begin() as c:
        c.execute(update(roles).values(key='administrator'))
    abandoned = env.version()
    assert env.auth.bootstrap('qa-only-cookie')[0].admin
    abandoned_key = env.manager.key('member', abandoned)
    # Model a restored database snapshot while the independently hosted KV
    # still contains the abandoned post-backup administrator projection.
    with env.writer.begin() as c:
        c.execute(update(roles).values(key='reader'))
        c.execute(update(security_state).where(security_state.c.id == 1).values(**backup_state))
    with env.writer.begin() as c:
        c.execute(update(roles).values(description='New history'))
    current = env.version()
    assert current[:2] == abandoned[:2]  # Same DB namespace and integer epoch.
    assert current[2] != abandoned[2]
    assert env.manager.key('member', current) != abandoned_key
    assert abandoned_key in env.cache.values
    assert not env.replica.bootstrap('qa-only-cookie')[0].admin


@pytest.mark.parametrize('damage', ['garbage', 'truncated', 'other-user', 'other-version', 'other-namespace'])
def test_tampered_or_replayed_cache_is_a_db_miss(identity_cache, damage):
    env = identity_cache
    expected = env.auth.view('qa-only-cookie')
    key = next(iter(env.cache.values))
    value = env.cache.values[key]
    if damage == 'garbage':
        env.cache.values[key] = b'forged-admin'
    elif damage == 'truncated':
        env.cache.values[key] = value[:-10]
    else:
        import json
        data = json.loads(env.sealer.decrypt(value))
        data[{'other-user': 'userId', 'other-version': 'version',
              'other-namespace': 'key'}[damage]] = 'wrong'
        env.cache.values[key] = env.sealer.encrypt(json.dumps(data).encode())
    assert env.replica.view('qa-only-cookie') == expected


def test_lost_kv_writes_outage_and_failed_set_fall_back_to_database(identity_cache):
    env = identity_cache
    expected = env.auth.view('qa-only-cookie')
    env.cache.values.clear()  # Sentinel failover/eviction is only a miss.
    assert env.replica.view('qa-only-cookie') == expected
    env.cache.unavailable = True
    assert env.auth.view('qa-only-cookie') == expected
    assert env.auth.authenticate('qa-only-cookie').allows('vps.read')
    assert env.repo.engine.pool.checkedout() == 0


def test_missing_cookie_rejected_without_database(identity_cache):
    env = identity_cache
    def no_sql(*args):
        raise AssertionError('Empty cookie performed SQL')
    event.listen(env.repo.engine, 'before_cursor_execute', no_sql)
    try:
        with pytest.raises(DomainError) as error:
            env.auth.view('')
        assert error.value.code == 'unauthenticated'
    finally:
        event.remove(env.repo.engine, 'before_cursor_execute', no_sql)


def test_miss_race_retries_and_never_uses_old_grants(identity_cache, monkeypatch):
    env = identity_cache
    original = Records.roles_by_id
    once = []
    def raced(records, ids):
        result = original(records, ids)
        if not once:
            once.append(True)
            with env.writer.begin() as c:
                c.execute(update(roles).values(permissions='["project.read"]'))
        return result
    monkeypatch.setattr(Records, 'roles_by_id', raced)
    principal, result = env.auth.bootstrap('qa-only-cookie')
    assert not principal.allows('vps.read') and principal.allows('project.read')
    assert result['roles'][0]['permissions'] == ['project.read']
    assert env.repo.engine.pool.checkedout() == 0


def test_ordinary_auth_miss_race_and_outage_keep_live_permissions(identity_cache, monkeypatch):
    env = identity_cache
    original = Records.roles_by_id
    raced = []
    def changed(records, ids):
        result = original(records, ids)
        if not raced:
            raced.append(True)
            with env.writer.begin() as c:
                c.execute(update(roles).values(permissions='["project.read"]'))
        return result
    monkeypatch.setattr(Records, 'roles_by_id', changed)
    current = env.auth.authenticate('qa-only-cookie')
    assert current.allows('project.read') and not current.allows('vps.read')
    env.cache.unavailable = True
    with env.writer.begin() as c:
        c.execute(update(roles).values(permissions='["vps.read"]'))
    current = env.replica.authenticate('qa-only-cookie')
    assert current.allows('vps.read') and not current.allows('project.read')
    assert env.repo.engine.pool.checkedout() == env.writer.pool.checkedout() == 0


def test_delayed_old_fill_cannot_overwrite_current_generation(identity_cache):
    env = identity_cache
    old_version = env.version()
    entered, release = threading.Event(), threading.Event()
    def delayed(key, value):
        entered.set()
        assert release.wait(5)
    env.cache.before_set = delayed
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(env.auth.view, 'qa-only-cookie')
        try:
            assert entered.wait(5)
            # The cache SET occurs after releasing the reader's pool_size=1
            # checkout; another request on that same API can proceed.
            assert env.repo.engine.pool.checkedout() == 0
            with env.writer.begin() as c:
                c.execute(update(roles).values(permissions='["project.read"]'))
            env.cache.before_set = None
            assert env.replica.bootstrap('qa-only-cookie')[0].allows('project.read')
        finally:
            release.set()
        pending.result(5)
    assert env.manager.key('member', old_version) in env.cache.values
    assert not env.auth.bootstrap('qa-only-cookie')[0].allows('vps.read')


def test_repeated_generation_races_use_consistent_uncached_fallback(identity_cache, monkeypatch):
    env = identity_cache
    original = Records.security_version
    calls = []
    def changed(records):
        version = original(records)
        calls.append(True)
        return version[0], version[1]+1, version[2]
    monkeypatch.setattr(Records, 'security_version', changed)
    assert env.auth.bootstrap('qa-only-cookie')[0].allows('vps.read')
    assert len(calls) == 3 and not env.cache.values
    assert env.repo.engine.pool.checkedout() == 0


def test_fallback_does_not_mix_old_membership_with_new_administrator_role(identity_cache, monkeypatch):
    env = identity_cache
    original_version, original_roles = Records.security_version, Records.roles_by_id
    reads = []
    def changed(records):
        version = original_version(records)
        return version[0], version[1]+1, version[2]
    def roles_changed_between_selects(records, ids):
        reads.append(True)
        if len(reads) == 4:  # Fourth attempt is the uncached consistent fallback.
            with env.writer.begin() as c:
                # This transaction never grants this user administrator access:
                # the role becomes admin only after their membership is revoked.
                c.execute(update(memberships).values(status='revoked'))
                c.execute(update(roles).values(key='administrator', permissions='["*"]'))
        return original_roles(records, ids)
    monkeypatch.setattr(Records, 'security_version', changed)
    monkeypatch.setattr(Records, 'roles_by_id', roles_changed_between_selects)
    principal = env.auth.bootstrap('qa-only-cookie')[0]
    assert len(reads) == 4
    assert not principal.admin and principal.allows('vps.read')
    assert not env.replica.bootstrap('qa-only-cookie')[0].admin


def test_ordinary_auth_write_storm_fallback_is_consistent(identity_cache, monkeypatch):
    env = identity_cache
    original_version, original_join = Records.security_version, Records.role_grants
    versions, joined = [], []
    def changed_version(records):
        version = original_version(records)
        versions.append(True)
        return version[0], version[1]+1, version[2]
    def changed_grants(records, user_id):
        if not joined:
            joined.append(True)
            with env.writer.begin() as c:
                # The user never owns this promoted administrator membership
                # in a committed state. Fallback must use one coherent DB view.
                c.execute(update(memberships).values(status='revoked'))
                c.execute(update(roles).values(key='administrator', permissions='["*"]'))
        return original_join(records, user_id)
    monkeypatch.setattr(Records, 'security_version', changed_version)
    monkeypatch.setattr(Records, 'role_grants', changed_grants)
    principal = env.auth.authenticate('qa-only-cookie')
    assert len(versions) == 3 and len(joined) == 1 and not env.cache.values
    assert not principal.admin and principal.allows('vps.read')
    assert env.repo.engine.pool.checkedout() == 0


def test_postgres_truncate_advances_epoch(identity_cache):
    env = identity_cache
    if env.writer.dialect.name != 'postgresql':
        pytest.skip('SQLite has no TRUNCATE')
    before = env.version()
    with env.writer.begin() as c:
        c.exec_driver_sql('TRUNCATE identity_roles CASCADE')
    assert env.version()[1] > before[1]


def test_postgres_miss_verification_overrides_engine_repeatable_read(identity_cache, monkeypatch):
    env = identity_cache
    if env.writer.dialect.name != 'postgresql':
        pytest.skip('PostgreSQL isolation level')
    env.repo.engine = env.repo.engine.execution_options(isolation_level='REPEATABLE READ')
    original = Records.roles_by_id
    once = []
    def raced(records, ids):
        result = original(records, ids)
        if not once:
            once.append(True)
            with env.writer.begin() as c:
                c.execute(update(roles).values(permissions='["project.read"]'))
        return result
    monkeypatch.setattr(Records, 'roles_by_id', raced)
    principal = env.auth.bootstrap('qa-only-cookie')[0]
    assert principal.allows('project.read') and not principal.allows('vps.read')
