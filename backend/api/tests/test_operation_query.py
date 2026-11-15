from platform_backend.api.tests.support import store, api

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
