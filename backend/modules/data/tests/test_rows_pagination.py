"""Row result boundaries, mixed-version results and live cursor authorization."""

from copy import deepcopy
from dataclasses import replace

import pytest
from pydantic import create_model

from platform_backend.api.data.requests import Rows
from platform_backend.api.tests.support import api
from platform_backend.common.errors import DomainError
from platform_backend.common.models import Model
from platform_backend.modules.data.catalog import DataResult
from platform_backend.modules.data.models import Scope
from platform_backend.modules.data.service import AccessWorker

from .test_catalog import ADMIN, reader, setup, store


class TableBrowser:
    def execute(self, connection, resource, credential, action, request, cancelled):
        assert action == 'rows' and 'cursor' not in request
        after = int((request.get('after') or {}).get('id', 0))
        total, limit = 1200, request['limit']
        ids = range(after + 1, min(after + limit, total) + 1)
        more = after + len(ids) < total
        return {
            'columns': [{'name': 'id'}],
            'rows': [[str(item)] for item in ids],
            'rowCount': len(ids),
            'primaryKey': ['id'],
            'nextKey': {'id': str(ids[-1])} if more else None,
            'truncated': more,
            'editable': True,
        }


def new_worker(service, principal):
    return AccessWorker(service, lambda _: principal, lambda _: 'fixture-secret', TableBrowser())


def request(**changes):
    return Rows.model_validate({'table': 'items', 'limit': 1000, **changes}).model_dump(by_alias=True)


def test_http_rows_continuation_does_not_skip_unseen_native_rows(api, setup):
    service, _, resource, *_ = setup
    principal = api.app.state.identity
    worker = AccessWorker(service, principal.repository.principal, lambda _: 'fixture-secret', TableBrowser())
    rows_path = f'/api/v1/data-resources/{resource.id}/rows'

    def run_page(key, **body):
        response = api.post(
            rows_path, json={'table': 'items', 'limit': 1000, **body},
            headers={'Idempotency-Key': key},
        )
        assert response.status_code == 202, response.text
        assert worker.tick()
        result_path = '/api/v1/data-access-jobs/' + response.json()['id'] + '/result'
        return result_path, api.get(result_path).json()

    result_path, first = run_page('first')
    assert first['rowCount'] == 200 and first['nextOffset'] == 200
    assert first['nextKey'] == {'id': '200'} and first['truncated'] and first['nextCursor']
    assert first['rows'] == [[str(item)] for item in range(1, 201)]

    _, following = run_page('next', cursor=first['nextCursor'])
    assert following['rows'] == [[str(item)] for item in range(201, 401)]
    _, legacy = run_page('legacy', after=first['nextKey'])
    assert legacy['rows'] == following['rows']

    offset_page = api.get(result_path, params={'offset': 200, 'limit': 37}).json()
    assert offset_page['nextKey'] == {'id': '237'} and offset_page['nextOffset'] == 237
    _, offset_following = run_page('offset', cursor=offset_page['nextCursor'])
    assert offset_following['rows'][0] == ['238']
    empty_slice = api.get(result_path, params={'offset': 1000}).json()
    assert empty_slice['rows'] == [] and empty_slice['nextCursor'] is None
    assert empty_slice['paginationMode'] == 'unavailable'
    assert empty_slice['paginationReason'] == 'missing_page_boundary'

    invalid = api.post(
        rows_path, json={'table': 'items', 'cursor': first['nextCursor'], 'after': first['nextKey']},
        headers={'Idempotency-Key': 'invalid'},
    )
    assert invalid.status_code == 422


def test_row_cursor_checks_live_permissions_identity_and_selection(setup):
    service, cluster, resource, a, b, read, *_ = setup
    actor = replace(reader(a), session_id='original-session')
    other_read = service.create_connection(ADMIN, {
        'clusterId': cluster.id, 'name': 'Other read connection', 'database': 'other-database',
        'purpose': 'browsing-read', 'host': read.host, 'port': read.port,
        'credentialRef': read.credentialRef,
    })
    other_resource = service.create_resource(ADMIN, cluster.id, {
        'name': 'other-database', 'kind': 'postgresql-database',
        'readConnectionId': other_read.id, 'bindings': [Scope(projectId=a.id)],
    })
    initial = service.submit(actor, resource.id, 'rows', request(), 'initial')
    assert new_worker(service, actor).tick()
    cursor = service.job(actor, initial.id, result=True)['nextCursor']

    for who, resource_id, params in [
        (replace(actor, session_id='second-session'), resource.id, {}),
        (replace(actor, user_id='another-reader'), resource.id, {}),
        (actor, resource.id, {'schema': 'other'}),
        (actor, resource.id, {'table': 'other'}),
        (actor, resource.id, {'filters': {'name': 'other'}}),
        (actor, other_resource.id, {}),
        (replace(actor, grants=actor.grants + (('project', b.id, ('data.content.read',)),)), resource.id, {}),
    ]:
        with pytest.raises(DomainError, match='Invalid or expired cursor'):
            service.submit(who, resource_id, 'rows', request(cursor=cursor, **params), 'different-context')
    with pytest.raises(DomainError, match='Invalid or expired cursor'):
        service.submit(actor, resource.id, 'rows', request(cursor='!' + cursor[1:]), 'tampered')

    revoked = replace(actor, grants=())
    with pytest.raises(DomainError, match='Permission denied'):
        service.submit(revoked, resource.id, 'rows', request(cursor=cursor), 'revoked')
    with pytest.raises(DomainError, match='Permission denied'):
        service.job(revoked, initial.id, result=True)

    continuing = service.submit(actor, resource.id, 'rows', request(cursor=cursor), 'continue')
    service.update(ADMIN, 'connections', read.id, read.revision, {'name': 'Renamed read connection'})
    with pytest.raises(DomainError, match='Invalid or expired cursor'):
        service.submit(actor, resource.id, 'rows', request(cursor=cursor), 'stale-connection')
    assert service.submit(actor, resource.id, 'rows', request(cursor=cursor), 'continue') == continuing

    refreshed = service.submit(actor, resource.id, 'rows', request(), 'fresh-version')
    worker = new_worker(service, actor)
    assert worker.tick()  # Pre-existing queued job must reject stale revision.
    assert service.job(actor, continuing.id).status == 'failed'
    assert worker.tick()
    fresh_cursor = service.job(actor, refreshed.id, result=True)['nextCursor']
    service.update(ADMIN, 'resources', resource.id, resource.revision, {'bindings': resource.bindings})
    with pytest.raises(DomainError, match='Invalid or expired cursor'):
        service.submit(actor, resource.id, 'rows', request(cursor=fresh_cursor), 'stale-resource')


def test_legacy_job_result_and_request_digest_are_compatible(setup):
    service, _, resource, a, _, read, *_ = setup
    actor = reader(a)
    old_payload = request()
    old_payload.pop('cursor')
    job = service.submit(actor, resource.id, 'rows', old_payload, 'same')
    assert service.submit(actor, resource.id, 'rows', request(), 'same').id == job.id
    claim = service.repository.claim('old-worker')
    queued = service.decrypt(claim['input'])
    assert queued['request'] == old_payload
    native = TableBrowser().execute(None, None, None, 'rows', queued['request'], None)
    legacy = service.encrypt({
        'jobId': job.id,
        '_connection': {'id': read.id, 'revision': read.revision, 'maxBytes': 104857600},
        **native,
    })
    assert service.repository.finish(claim, 'succeeded', result=legacy)
    result = DataResult.model_validate(service.job(actor, job.id, result=True))
    assert result.nextKey == {'id': '200'} and result.nextCursor is None
    assert result.paginationMode == 'keyset'


def test_new_worker_result_passes_strict_legacy_api_model(setup):
    service, _, resource, a, *_ = setup
    actor = reader(a)
    job = service.submit(actor, resource.id, 'rows', request(), 'new-worker')
    assert new_worker(service, actor).tick()
    with service.repository.read_transaction() as records:
        raw_result = service.decrypt(records.job_row(job.id)['result'])

    assert raw_result.pop('jobId') == job.id
    assert raw_result.pop('_connection')['rows']['resource'] == resource.id
    # Legacy APIs removed the two private fields and forbid additions to the model.
    legacy = create_model('LegacyDataResult', __base__=Model, **{
        name: (field.annotation, deepcopy(field))
        for name, field in DataResult.model_fields.items()
        if name not in {'nextCursor', 'paginationMode', 'paginationReason'}
    })
    assert legacy.model_validate(raw_result).nextKey == {'id': '1000'}
