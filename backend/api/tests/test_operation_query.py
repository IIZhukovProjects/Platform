import base64
import json
import time

from platform_backend.api.tests.support import store, api
from platform_backend.common.cursors import CursorCodec, principal_scope
from platform_backend.modules.identity.passwords import token_hash
from platform_backend.modules.identity.permissions import Principal


def test_operation_cursor_is_stable_and_filters_apply_before_limit(api, store):
    wanted = {store.enqueue('vps_one', 'vps.command', {'argv': ['true']}, str(i))['id'] for i in range(5)}
    for i in range(105):
        store.enqueue('vps_one', 'vps.observe', {}, str(i))
    page = api.get('/api/v1/operations', params={'vpsId': 'vps_one', 'kind': 'vps.command', 'limit': 2}).json()
    seen = {item['id'] for item in page['data']}
    cursor = page['page']['nextCursor']
    assert cursor
    assert api.get('/api/v1/operations', params={'kind': 'vps.observe', 'cursor': cursor}).status_code == 422
    while page['page']['hasMore']:
        page = api.get('/api/v1/operations', params={'vpsId': 'vps_one', 'kind': 'vps.command', 'limit': 2, 'cursor': page['page']['nextCursor']}).json()
        identities = {item['id'] for item in page['data']}
        assert not seen & identities
        seen.update(identities)
    assert seen == wanted
    assert api.get('/api/v1/operations?targetType=application').json()['data'] == []
    assert api.get('/api/v1/operations?status=invented').status_code == 422
    assert api.get('/api/v1/operations?cursor=invalid').status_code == 422


def test_operation_list_hides_legacy_automatic_probes(api, store):
    manual = store.enqueue('vps_one', 'vps.observe', {}, 'manual')
    legacy = store.enqueue('vps_one', 'vps.observe', {}, 'scheduled-100')
    page = api.get('/api/v1/operations', params={'vpsId': 'vps_one', 'limit': 1}).json()
    assert [item['id'] for item in page['data']] == [manual['id']]
    history = api.get('/api/v1/operations', params={'kind': 'vps.observe'}).json()
    assert {item['id'] for item in history['data']} == {legacy['id'], manual['id']}


def test_operation_cursor_rejects_tampering_expiry_and_legacy_unsigned_cursor(api, store):
    for i in range(3):
        store.enqueue('vps_one', 'vps.command', {}, str(i))
    path = '/api/v1/operations'
    filters = dict.fromkeys(('vpsId', 'kind', 'status', 'targetType', 'targetId', 'scope'))
    actor = Principal('service:control', True)
    binding = {'filters': filters, 'scope': principal_scope(actor)}
    response = api.get(path, params={'limit': 1, 'summary': True})
    assert response.status_code == 200 and response.json()['page']['total'] is None
    cursor = response.json()['page']['nextCursor']
    point = {'at': time.time(), 'id': 'operation'}
    stale = CursorCodec(store.encrypt, store.decrypt, clock=lambda: 0).encode(
        'vps.operations', binding, point,
    )
    wrong_purpose = CursorCodec(store.encrypt, store.decrypt).encode('vps.audit', binding, point)
    legacy = base64.urlsafe_b64encode(json.dumps(point).encode()).decode()
    for invalid in ('!' + cursor[1:], stale, wrong_purpose, legacy):
        assert api.get(path, params={'limit': 1, 'cursor': invalid}).status_code == 422


def seed_session(records, user_id, session_id, *, administrator):
    now = time.time()
    if records.one('users', id=user_id) is None:
        records.add(
            'users', id=user_id, name=user_id, login=user_id, email=f'{user_id}@example.invalid',
            status='active', is_admin=administrator, email_verified=True, created_at=now, revision=1,
        )
    token = f'test-only-cookie-{session_id}'
    records.add(
        'sessions', id=session_id, user_id=user_id, token_hash=token_hash(token),
        csrf=f'test-only-csrf-{session_id}', created_at=now, last_seen_at=now,
        expires_at=now + 3600, revoked=False,
    )
    return token


def test_operation_cursor_is_scoped_to_the_current_authenticated_session(api, store):
    for index in range(3):
        store.enqueue('vps_one', 'vps.command', {}, str(index))
    repo = api.app.state.identity.repository
    with repo.transaction() as records:
        session1 = seed_session(records, 'page-admin', 'session-one', administrator=True)
        session2 = seed_session(records, 'page-admin', 'session-two', administrator=True)
    api.headers.pop('Authorization')
    api.cookies.set('platform_session', session1)
    path = '/api/v1/operations'
    page = api.get(path, params={'limit': 1})
    assert page.status_code == 200, page.text
    params = {'limit': 1, 'cursor': page.json()['page']['nextCursor']}
    assert api.get(path, params=params).status_code == 200
    api.cookies.set('platform_session', session2)
    assert api.get(path, params=params).status_code == 422
    api.cookies.set('platform_session', session1)
    with repo.transaction() as records:
        records.change('users', 'page-admin', status='disabled')
    assert api.get(path, params=params).status_code == 401


def test_secret_pages_preserve_legacy_directory_and_enforce_live_http_grants(api):
    secrets = '/api/v1/secrets'
    page_path = secrets + '/page'
    for index in range(3):
        created = api.post(secrets, json={'name': f'Secret {index}', 'value': 'sample-value'})
        assert created.status_code == 201, created.text
    assert isinstance(api.get(secrets).json(), list)
    repo = api.app.state.identity.repository
    with repo.transaction() as records:
        token = seed_session(records, 'page-reader', 'secret-page-session', administrator=False)
        records.add(
            'roles', id='page-role', key='page-test', name='Page test', description='',
            permissions='["secret.read"]', scope_types='["platform"]', built_in=False,
        )
        records.add(
            'memberships', id='page-membership', user_id='page-reader', role_id='page-role',
            scope_type='platform', project_id='', status='active', created_at=time.time(), revision=1,
        )
    api.headers.pop('Authorization')
    api.cookies.set('platform_session', token)
    first = api.get(page_path, params={'limit': 1})
    assert first.status_code == 200 and first.headers['Cache-Control'] == 'no-store'
    page = first.json()
    assert len(page['items']) == 1 and page['hasMore'] and page['nextCursor']
    assert 'sample-value' not in first.text
    assert api.get(page_path, params={'limit': 201}).status_code == 422
    assert api.get(page_path, params={'status': 'invalid'}).status_code == 422
    with repo.transaction() as records:
        records.change('memberships', 'page-membership', status='revoked')
    assert api.get(page_path, params={'cursor': page['nextCursor']}).status_code == 422
    assert api.get(page_path).json() == {'items': [], 'nextCursor': None, 'hasMore': False}
    with repo.transaction() as records:
        records.change('users', 'page-reader', status='disabled')
    assert api.get(page_path).status_code == 401
