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
    assert len(queries)==4,queries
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
