"""Content delete is distinct from replace; queue metadata is server-owned."""

import json

import pytest
from pydantic import ValidationError

from platform_backend.api.data.requests import KeyMutation
from platform_backend.infrastructure.tests.test_native_data import redis_service
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.data.repository import DataRepository
from platform_backend.modules.data.service import DataService, AccessWorker
from platform_backend.modules.vps.tests.support import store

ADMIN = Principal('admin', True)


@pytest.fixture
def kv(store):
    service = DataService(DataRepository(store.engine), store.encrypt, store.decrypt, lambda *args: None)
    cluster = service.create_cluster(ADMIN, dict(name='KV QA', kind='kv', engine='valkey', management='external', bindings=[]))
    connections = [service.create_connection(ADMIN, dict(clusterId=cluster.id, name=purpose,
        purpose=purpose, host='127.0.0.1', port=6379, database='demo',
        credentialRef='qa-credential', tlsMode='disable')) for purpose in ('browsing-read', 'browsing-write')]
    resource = service.create_resource(ADMIN, cluster.id, dict(kind='kv-namespace', name='demo',
        readConnectionId=connections[0].id, writeConnectionId=connections[1].id, bindings=[]))
    return service, resource, connections


def actor(*rights):
    return Principal('user', False, (('platform', None, ('data.resource.read', *rights)),))


def payload(operation='delete'):
    return KeyMutation(key='key', operation=operation, value='replacement' if operation == 'replace' else None).model_dump()


def test_delete_only_uses_technical_write_connection_without_content_write(kv):
    service, resource, connections = kv
    deleter = actor('data.content.delete')
    job = service.submit(deleter, resource.id, 'keys.mutate', payload(), 'delete')
    assert job.write and job.requiredPermission == 'data.content.delete'
    assert 'data.content.write' not in service.get(deleter, 'resources', resource.id).allowedActions
    assert service.job(deleter, job.id).id == job.id
    seen = []
    class Browser:
        def execute(self, connection, resource, credential, action, request, cancelled):
            seen.append((connection.id, action, request['operation']))
            return {'affectedRows': 1}
    worker = AccessWorker(service, lambda _: deleter, lambda _: 'qa-only', Browser())
    assert worker.tick()
    assert seen == [(connections[1].id, 'keys.mutate', 'delete')]
    assert service.job(deleter, job.id).status == 'succeeded'
    assert service.job(deleter, job.id, result=True)['affectedRows'] == 1
    with service.repository.transaction() as records:
        row = records.job_row(job.id)
        assert row['input'] is None
        assert json.loads(row['payload'])['requiredPermission'] == 'data.content.delete'


def test_write_and_delete_do_not_imply_each_other_and_client_flags_do_not_override(kv):
    service, resource, _ = kv
    for who, operation in [(actor('data.content.write'), 'delete'),
                           (actor('data.content.delete'), 'replace')]:
        with pytest.raises(DomainError, match='Permission denied'):
            service.submit(who, resource.id, 'keys.mutate', payload(operation), operation)
    with pytest.raises(ValidationError):
        KeyMutation.model_validate({**payload('replace'), 'requiredPermission': 'data.content.delete'})
    # Even an internal caller's unvalidated flags never choose authority.
    with pytest.raises(DomainError, match='data.content.write'):
        service.submit(actor('data.content.delete'), resource.id, 'keys.mutate',
            {**payload('replace'), 'write': False, 'requiredPermission': 'data.content.delete'}, 'forged')
    job = service.submit(actor('data.content.write'), resource.id, 'keys.mutate', payload('replace'), 'replace')
    assert job.requiredPermission == 'data.content.write'
    assert service.cancel(actor('data.content.write'), job.id).status == 'cancelled'


@pytest.mark.parametrize('point', ['queued', 'completed'])
def test_revoked_delete_blocks_dispatch_job_result_and_cancel_even_if_write_remains(kv, point):
    service, resource, _ = kv
    deleter, revoked = actor('data.content.delete'), actor('data.content.write', 'data.content.read')
    job = service.submit(deleter, resource.id, 'keys.mutate', payload(), 'delete')
    class Browser:
        def execute(self, *args):
            if point == 'queued':
                pytest.fail('A revoked delete reached the database')
            return {'affectedRows': 1}
    assert AccessWorker(service, lambda _: revoked if point == 'queued' else deleter,
        lambda _: 'qa-only', Browser()).tick()
    assert service.job(ADMIN, job.id).status == ('failed' if point == 'queued' else 'succeeded')
    for action in (lambda: service.job(revoked, job.id), lambda: service.job(revoked, job.id, result=True),
                   lambda: service.cancel(revoked, job.id)):
        with pytest.raises(DomainError, match='data.content.delete'):
            action()


def test_new_write_job_does_not_require_delete_for_queued_or_result_access(kv):
    service, resource, _ = kv
    writer = actor('data.content.write')
    job = service.submit(writer, resource.id, 'keys.mutate', payload('replace'), 'replace')
    class Browser:
        def execute(self, *args):
            return {'affectedRows': 1}
    AccessWorker(service, lambda _: writer, lambda _: 'qa-only', Browser()).tick()
    assert service.job(writer, job.id, result=True)['affectedRows'] == 1
    with pytest.raises(DomainError, match='data.content.write'):
        service.job(actor('data.content.delete'), job.id, result=True)


def test_marker_cannot_conflict_with_encrypted_request_at_dispatch(kv):
    service, resource, _ = kv
    job = service.submit(ADMIN, resource.id, 'keys.mutate', payload('replace'), 'replace')
    with service.repository.transaction() as records:
        records.save_job(job.model_copy(update={'requiredPermission': 'data.content.delete'}))
    class Browser:
        def execute(self, *args):
            pytest.fail('A mismatched permission reached the database')
    AccessWorker(service, lambda _: actor('data.content.delete'), lambda _: 'qa-only', Browser()).tick()
    assert service.job(ADMIN, job.id).status == 'failed'


@pytest.mark.parametrize('operation', ['delete', 'replace'])
def test_legacy_jobs_keep_safe_write_requirement_and_results_fail_closed_when_operation_is_lost(kv, operation):
    service, resource, _ = kv
    both = actor('data.content.write', 'data.content.delete')
    job = service.submit(both, resource.id, 'keys.mutate', payload(operation), 'legacy')
    with service.repository.transaction() as records:
        records.save_job(job.model_copy(update={'requiredPermission': None}))
        assert 'requiredPermission' not in json.loads(records.job_row(job.id)['payload'])
    with pytest.raises(DomainError, match='data.content.write'):
        service.job(actor('data.content.delete'), job.id)
    if operation == 'delete':
        with pytest.raises(DomainError, match='data.content.delete'):
            service.job(actor('data.content.write'), job.id)
    else:
        assert service.job(actor('data.content.write'), job.id).id == job.id
    class Browser:
        def execute(self, *args):
            return {'affectedRows': 1}
    AccessWorker(service, lambda _: both, lambda _: 'qa-only', Browser()).tick()
    assert service.job(both, job.id, result=True)['affectedRows'] == 1
    with pytest.raises(DomainError, match='data.content.delete'):
        service.job(actor('data.content.write'), job.id, result=True)


def test_native_delete_only_worker_uses_actual_cas_token(kv, redis_service):
    from platform_backend.infrastructure.data.valkey import ValkeyBrowser
    from threading import Event
    service, resource, connections = kv
    port, secret, admin = redis_service
    connections = [service.update(ADMIN, 'connections', c.id, c.revision, {'port': port}) for c in connections]
    admin.set('demo:key', 'kept')
    browser = ValkeyBrowser('127.0.0.0/8')
    preview = browser.execute(connections[0], resource, secret, 'keys.read', {'key': 'key', 'limit': 100}, Event())
    deleter = actor('data.content.delete')
    job = service.submit(deleter, resource.id, 'keys.mutate',
        {**payload(), 'expectedToken': preview['token']}, 'native-delete')
    assert AccessWorker(service, lambda _: deleter, lambda _: secret, browser).tick()
    assert service.job(deleter, job.id).status == 'succeeded'
    assert not admin.exists('demo:key')
