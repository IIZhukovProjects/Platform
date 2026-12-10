"""Query budgets and live authorization for UI read models."""
from contextlib import contextmanager
import json
import time
from sqlalchemy import event, insert, select, update, func
from platform_backend.api.tests.support import api, store
from platform_backend.modules.vps.repository import hosts
from platform_backend.modules.vps import state_repository
from platform_backend.modules.identity.passwords import token_hash
from platform_backend.modules.network.repository import audit


@contextmanager
def reads(engine):
    statements=[]
    def capture(c,cursor,statement,parameters,context,many):
        if statement.lstrip().upper().startswith('SELECT'):
            statements.append(statement)
    event.listen(engine,'before_cursor_execute',capture)
    try:yield statements
    finally:event.remove(engine,'before_cursor_execute',capture)


def test_vps_list_has_bounded_reads_and_never_enrolls_agents(api,store):
    original=store.host('vps_one')
    with store.engine.begin() as c:
        c.execute(insert(hosts),[{**original,'id':'vps_'+str(n),'name':'node-'+str(n),'mesh_ip':'10.99.0.'+str(n+1)} for n in range(20)])
    with reads(store.engine) as queries:
        response=api.get('/api/v1/vps?limit=5')
    assert response.status_code==200
    assert len(response.json()['data'])==5
    assert response.json()['page']['hasMore']
    assert len(queries)<=5,queries
    assert not any('FOR UPDATE' in q.upper() for q in queries)
    with store.engine.connect() as c:
        assert c.scalar(select(func.count()).select_from(state_repository.agents))==0
        row=c.execute(select(audit).order_by(audit.c.created_at.desc())).mappings().first()
        assert row['status']==200 and row['finished_at'] is not None
    state_repository.ensure_agent(store,'vps_one')
    with store.engine.begin() as c:
        c.execute(update(state_repository.agents).where(state_repository.agents.c.host_id=='vps_one').values(desired_status='revoked'))
    value=api.get('/api/v1/vps/vps_one').json()['entities']['vps']['vps_one']
    assert 'vps.command' not in value['allowedActions']


def test_operations_page_reads_steps_in_one_batch(api,store):
    for i in range(25):
        job=store.enqueue('vps_one','vps.command',{'argv':['true']},'perf-'+str(i))
        state_repository.step(store,job['id'],'execute','running',1)
    with reads(store.engine) as queries:
        response=api.get('/api/v1/operations?limit=20')
    assert response.status_code==200
    assert len(response.json()['data'])==20
    assert len(queries)<=3,queries
    assert all(v['steps'][0]['key']=='execute' for v in response.json()['entities']['operations'].values())


def seed_user(records,identity):
    records.add('users',id=identity,name=identity,login=identity,email=identity+'@example.invalid',
        status='active',is_admin=False,email_verified=True,created_at=time.time(),revision=1)
    records.add('memberships',id='m_'+identity,user_id=identity,role_id='role_vps_read',
        scope_type='platform',project_id='',status='active',created_at=time.time(),revision=1)


def test_users_directory_is_three_queries_regardless_of_user_count(api):
    repo=api.app.state.identity.repository
    with repo.transaction() as records:
        for i in range(20):seed_user(records,'perf_user'+str(i))
    with reads(repo.engine) as queries:
        response=api.get('/api/v1/users')
    assert response.status_code==200
    assert len(response.json())==20
    assert len(queries)==3,queries
    assert all(u['platformRole']=='member' and len(u['membershipIds'])==1 for u in response.json())


def test_bootstrap_authenticates_once_and_roles_are_live(api):
    repo=api.app.state.identity.repository;now=time.time();token='session-test-only-token'
    with repo.transaction() as records:
        seed_user(records,'perf_member')
        records.add('sessions',id='session_perf',user_id='perf_member',token_hash=token_hash(token),
            csrf='csrf-test',created_at=now,last_seen_at=now,expires_at=now+3600,revoked=False)
    del api.headers['Authorization'];api.cookies.set('platform_session',token)
    with reads(repo.engine) as queries:
        response=api.get('/api/v1/bootstrap')
    assert response.status_code==200,response.text
    assert len(queries)==3,queries
    assert 'vps.read' in response.json()['session']['permissions']
    with repo.transaction() as records:
        records.change('memberships','m_perf_member',status='revoked')
    assert 'vps.read' not in api.get('/api/v1/bootstrap').json()['session']['permissions']
    with repo.transaction() as records:records.change('users','perf_member',status='disabled')
    assert api.get('/api/v1/bootstrap').status_code==401


def test_operation_summary_keeps_progress_and_lazy_loads_result(api,store):
    job=store.enqueue('vps_one','vps.command',{'argv':['true']},'summary')
    claimed=store.claim('worker')
    state_repository.step(store,job['id'],'execute','succeeded',1)
    store.finish(claimed,'succeeded',{'payload':'x'*10000})
    full=api.get('/api/v1/operations/'+job['id']).json()['entities']['operations'][job['id']]
    response=api.get('/api/v1/operations?summary=true')
    summary=response.json()['entities']['operations'][job['id']]
    assert summary['progress']==full['progress']
    assert summary['steps']==[] and summary['result']=={}
    assert full['result']['payload']=='x'*10000 and full['steps']


def add_session(repo, identity, token, *, age=0, expires=None):
    now = time.time()
    with repo.transaction() as records:
        seed_user(records, identity)
        records.add('sessions', id='s_'+identity, user_id=identity,
            token_hash=token_hash(token), csrf='csrf-test', created_at=now-120,
            last_seen_at=now-age, expires_at=expires if expires is not None else now+3600,
            revoked=False)
    return repo.one('sessions', id='s_'+identity)


def test_cookie_auth_reads_session_user_once_without_password_hash_and_keeps_roles_live(api):
    repo = api.app.state.identity.repository
    auth = api.app.state.identity.sessions
    add_session(repo, 'auth_budget', 'test-auth-token')
    with reads(repo.engine) as queries:
        actor = auth.authenticate('test-auth-token')
    assert actor.allows('vps.read')
    assert len(queries) == 2, queries
    assert 'password_hash' not in ' '.join(queries)
    assert 'JOIN identity_users' in queries[0]
    with repo.transaction() as records:
        records.change('memberships', 'm_auth_budget', status='revoked')
    assert not auth.authenticate('test-auth-token').allows('vps.read')


def test_activity_touch_uses_one_connection_at_a_time_without_identity_writer_lock(api, monkeypatch):
    from sqlalchemy import create_engine
    repo = api.app.state.identity.repository
    auth = api.app.state.identity.sessions
    before = add_session(repo, 'auth_touch', 'test-touch-token', age=90)
    engine = create_engine(repo.engine.url, pool_size=1, max_overflow=0, pool_timeout=.05)
    monkeypatch.setattr(repo, 'engine', engine)
    statements = []
    def capture(c, cursor, statement, params, context, many): statements.append(statement)
    event.listen(engine, 'before_cursor_execute', capture)
    def forbid_global_writer(): raise AssertionError('Activity must not take the global identity writer lock')
    monkeypatch.setattr(repo, 'transaction', forbid_global_writer)
    try:
        assert auth.authenticate('test-touch-token').allows('vps.read')
        assert engine.pool.checkedout() == 0
        assert len(statements) == 4, statements  # joined identity + grants + 2 conditional updates
        assert not any('advisory' in s or 'BEGIN IMMEDIATE' in s for s in statements)
        after = repo.one('sessions', id=before['id'])
        assert after['last_seen_at'] > before['last_seen_at']
        assert repo.one('users', id='auth_touch')['last_seen_at'] == after['last_seen_at']
    finally:
        event.remove(engine, 'before_cursor_execute', capture)
        engine.dispose()


def test_activity_touch_is_atomic_monotonic_and_cannot_extend_invalid_sessions(api):
    repo = api.app.state.identity.repository
    now = time.time()
    before = add_session(repo, 'auth_monotonic', 'test-monotonic-token', age=90)
    with repo.transaction() as records:
        # A concurrent request using a different session already advanced the user.
        records.change('users', 'auth_monotonic', last_seen_at=now+5)
    assert repo.touch_session(before, 'auth_monotonic', now, 3600)
    assert repo.one('users', id='auth_monotonic')['last_seen_at'] == now+5
    assert repo.one('sessions', id=before['id'])['last_seen_at'] == now
    # A stale reader cannot move activity timestamps backwards.
    assert not repo.touch_session(before, 'auth_monotonic', now-1, 3600)
    assert repo.one('sessions', id=before['id'])['last_seen_at'] == now
    assert repo.one('users', id='auth_monotonic')['last_seen_at'] == now+5
    current = repo.one('sessions', id=before['id'])
    assert not repo.touch_session(current, 'auth_monotonic', now-1, 3600)
    assert repo.one('sessions', id=before['id'])['last_seen_at'] == now
    for changes in ({'revoked': True}, {'expires_at': now-1}, {'last_seen_at': now-4000}):
        with repo.transaction() as records:
            records.change('sessions', before['id'], revoked=False,
                expires_at=now+3600, last_seen_at=now-90)
            records.change('sessions', before['id'], **changes)
        invalid = repo.one('sessions', id=before['id'])
        assert not repo.touch_session(invalid, 'auth_monotonic', now+10, 3600)
        assert repo.one('users', id='auth_monotonic')['last_seen_at'] == now+5
    with repo.transaction() as records:
        records.change('sessions', before['id'], revoked=False, expires_at=now+3600, last_seen_at=now-90)
        records.change('users', 'auth_monotonic', status='disabled')
    assert not repo.touch_session(repo.one('sessions', id=before['id']), 'auth_monotonic', now+10, 3600)
    assert repo.one('sessions', id=before['id'])['last_seen_at'] == now-90
