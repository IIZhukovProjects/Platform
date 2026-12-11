"""Only the reserved authenticated control actor bypasses human identity lookup."""

import json
import time

import pytest
from sqlalchemy import select, update

from platform_backend.api.tests.support import api, store
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.valkey import ValkeyBrowser
from platform_backend.infrastructure.tests.test_native_data import redis_service
from platform_backend.modules.data.repository import jobs
from platform_backend.modules.data.service import AccessWorker
from platform_backend.modules.identity.repository import IdentityRepository, users, roles
from platform_backend.modules.identity.service import Principal
from .test_kv_delete_permissions import kv, ADMIN, payload


@pytest.mark.parametrize('actor', [
    Principal('service:control', False),
    Principal('service:control', False, (('platform', None, ('data.resource.read', 'data.content.read')),)),
    Principal('service:control', True, session_id='human-session'),
    Principal('service:control', True, session_id=''),
    Principal('service:control', 1),
])
def test_weak_or_human_reserved_control_actor_is_rejected_before_enqueue(kv, actor):
    service, resource, _ = kv
    with pytest.raises(DomainError, match='Reserved control actor'):
        service.submit(actor, resource.id, 'keys.read', {'key': 'key', 'limit': 100}, 'weak-control')
    with service.repository.read_transaction() as records:
        assert list(records.connection.scalars(select(jobs.c.id))) == []


def test_real_control_bearer_native_kv_jobs_execute_without_creating_identity_user(kv, api, redis_service):
    _, resource, connections = kv
    service = api.app.state.data
    port, credential, native = redis_service
    identity = IdentityRepository(service.repository.engine)
    assert identity.one('users', id='service:control') is None
    for connection in connections:
        service.update(ADMIN, 'connections', connection.id, connection.revision, {'port': port})
    lookups = []
    def principal_for(actor_id):
        lookups.append(actor_id)
        return identity.principal(actor_id)
    worker = AccessWorker(service, principal_for, lambda _: credential, ValkeyBrowser('127.0.0.0/8'))
    root = '/api/v1/data-resources/' + resource.id + '/keys/'
    def execute(action, request, key):
        response = api.post(root + action, json=request, headers={'Idempotency-Key': key})
        assert response.status_code == 202, response.text
        job = response.json()
        assert job['actorId'] == 'service:control'
        assert worker.tick()
        status = api.get('/api/v1/data-access-jobs/' + job['id'])
        assert status.status_code == 200 and status.json()['status'] == 'succeeded', status.text
        result = api.get('/api/v1/data-access-jobs/' + job['id'] + '/result')
        assert result.status_code == 200, result.text
        return result.json()
    execute('mutations', payload('replace'), 'control-create')
    assert native.get('demo:key') == b'replacement'
    preview = execute('read', {'key': 'key', 'limit': 100}, 'control-read')
    assert preview['value'] == 'replacement' and preview['editable'] and preview['token']
    execute('mutations', {**payload(), 'expectedToken': preview['token']}, 'control-delete')
    assert not native.exists('demo:key')
    assert lookups == []  # Real resolver would reject the deliberately absent account.
    assert identity.one('users', id='service:control') is None


@pytest.mark.parametrize('actor_id', ['service:other', 'service:control:other', 'service:control-other'])
def test_other_service_names_use_real_identity_lookup_and_do_not_gain_admin(kv, actor_id):
    service, resource, _ = kv
    job = service.submit(Principal(actor_id, True), resource.id, 'keys.read',
        {'key': 'key', 'limit': 100}, 'other-service')
    identity = IdentityRepository(service.repository.engine)
    lookups = []
    def principal_for(value):
        lookups.append(value)
        return identity.principal(value)
    class NeverBrowser:
        def execute(self, *args):
            pytest.fail('A service name gained control authority')
    def never_secret(_):
        pytest.fail('An unknown actor resolved credentials')
    assert AccessWorker(service, principal_for, never_secret, NeverBrowser()).tick()
    assert lookups == [actor_id]
    assert service.job(ADMIN, job.id).status == 'failed'


@pytest.mark.parametrize('revoke', [None, 'permission', 'user-status'])
def test_real_human_identity_still_executes_or_fails_closed_after_revocation(kv, revoke):
    service, resource, _ = kv
    identity = IdentityRepository(service.repository.engine)
    permissions = ['data.resource.read', 'data.content.delete']
    with identity.transaction() as records:
        records.add('users', id='human', name='Human', login='human', email='qa@example.invalid',
            status='active', is_admin=False, email_verified=True,
            created_at=time.time(), last_seen_at=time.time(), revision=1)
        records.add('roles', id='delete-role', key='qa-delete', name='QA delete', description='',
            permissions=json.dumps(permissions), scope_types='["platform"]', built_in=False)
        records.add('memberships', id='membership', user_id='human', role_id='delete-role',
            scope_type='platform', project_id='', status='active', created_at=time.time(), revision=1)
    job = service.submit(identity.principal('human'), resource.id, 'keys.mutate', payload(), 'human-delete')
    if revoke:
        with service.repository.engine.begin() as connection:
            if revoke == 'permission':
                connection.execute(update(roles).where(roles.c.id == 'delete-role').values(
                    permissions='["data.resource.read","data.content.write"]'))
            else:
                connection.execute(update(users).where(users.c.id == 'human').values(status='blocked'))
    calls, lookups, resolved = [], [], []
    def principal_for(value):
        lookups.append(value)
        return identity.principal(value)
    def secret(_):
        resolved.append(True)
        return 'synthetic-only'
    class Browser:
        def execute(self, *args):
            calls.append(True)
            return {'affectedRows': 1}
    assert AccessWorker(service, principal_for, secret, Browser()).tick()
    assert lookups == ['human']
    assert service.job(ADMIN, job.id).status == ('failed' if revoke else 'succeeded')
    assert resolved == ([] if revoke else [True])
    assert calls == ([] if revoke else [True])
