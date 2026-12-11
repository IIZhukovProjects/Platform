"""Replace cannot implicitly remove an empty collection or accept nonfinite scores."""

import json
from threading import Event

import pytest
from pydantic import ValidationError

from platform_backend.api.data.requests import KeyMutation
from platform_backend.api.tests.support import api, store
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.valkey import ValkeyBrowser
from .test_native_data import models, redis_service


INVALID = [(kind, value) for kind, empty in [('hash', {}), ('list', []), ('set', []), ('zset', {})]
    for value in (empty, None)] + [('zset', {'member': score})
        for score in (float('nan'), float('inf'), -float('inf'), True, '1', 10**400)]


def request(kind, value):
    return dict(key='key', operation='replace', type=kind, value=value,
        expectedToken=None, ttlSeconds=None, keepTTL=True)


@pytest.mark.parametrize('kind,value', INVALID)
def test_api_model_and_driver_reject_invalid_replacement_before_any_native_io(kind, value, monkeypatch):
    with pytest.raises(ValidationError):
        KeyMutation.model_validate(request(kind, value))
    browser = ValkeyBrowser('127.0.0.0/8')
    monkeypatch.setattr(browser, 'client', lambda *args: pytest.fail('Invalid replacement reached native IO'))
    with pytest.raises(DomainError) as error:
        browser.execute(None, None, 'unused', 'keys.mutate', request(kind, value), Event())
    assert error.value.code == 'invalid_input'


@pytest.mark.parametrize('kind,value', [('string', ''), ('hash', {'field': ''}),
    ('list', ['']), ('set', ['']), ('zset', {'zero': 0, 'negative': -1, 'fraction': 1.5})])
def test_nonempty_collections_empty_string_and_explicit_ttl_zero_remain_valid(kind, value):
    item = KeyMutation.model_validate({**request(kind, value), 'ttlSeconds': 0})
    assert item.value == value and item.ttlSeconds == 0
    ValkeyBrowser._validate_replacement(item.model_dump())


@pytest.mark.parametrize('kind,value', INVALID)
def test_http_invalid_replacement_is_422_even_for_nonfinite_json(api, kind, value):
    response = api.post('/api/v1/data-resources/not-used/keys/mutations',
        content=json.dumps(request(kind, value)),
        headers={'Content-Type': 'application/json', 'Idempotency-Key': 'invalid-replacement'})
    assert response.status_code == 422, response.text


def test_native_invalid_replacements_preserve_key_and_empty_string_ttl_zero_are_explicit(redis_service):
    port, credential, admin = redis_service
    connection, resource = models(port)
    browser = ValkeyBrowser('127.0.0.0/8')
    admin.set('demo:key', 'retained', px=60000)
    original = admin.dump('demo:key')
    for kind, value in INVALID:
        with pytest.raises(DomainError):
            browser.execute(connection, resource, credential, 'keys.mutate', request(kind, value), Event())
        assert admin.dump('demo:key') == original
    snapshot = browser.execute(connection, resource, credential, 'keys.read', {'key': 'key', 'limit': 100}, Event())
    browser.execute(connection, resource, credential, 'keys.mutate',
        {**request('string', ''), 'expectedToken': snapshot['token']}, Event())
    assert admin.get('demo:key') == b'' and admin.pttl('demo:key') > 0
    snapshot = browser.execute(connection, resource, credential, 'keys.read', {'key': 'key', 'limit': 100}, Event())
    browser.execute(connection, resource, credential, 'keys.mutate',
        {**request('string', ''), 'expectedToken': snapshot['token'], 'ttlSeconds': 0}, Event())
    assert not admin.exists('demo:key')


@pytest.mark.parametrize('kind,value', [('hash', {}), ('list', []), ('set', []), ('zset', {})])
def test_explicit_delete_still_accepts_unused_empty_collection_value(kind, value):
    item = KeyMutation.model_validate({**request(kind, value), 'operation': 'delete'})
    assert item.operation == 'delete'
