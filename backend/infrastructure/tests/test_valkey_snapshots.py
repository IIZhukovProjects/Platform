"""Bounded complete previews, native WATCH snapshots and old read ACL safety."""

import hashlib
import json
import time
from threading import Event
from types import SimpleNamespace

import pytest
import redis

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.administration import NativeAdministration
from platform_backend.infrastructure.data.valkey import ValkeyBrowser
from .test_native_data import models, redis_service


def read_client(**operations):
    sizes = {name: lambda _: 0 for name in ('strlen', 'hlen', 'llen', 'scard', 'zcard')}
    return SimpleNamespace(**(sizes | operations))


@pytest.mark.parametrize('kind', ['hash', 'set'])
def test_scan_reads_all_pages_deduplicates_and_only_complete_preview_is_editable(kind):
    calls = []
    values = {b'a': b'one', b'b': b'two', b'c': b'three'}
    pages = {0: (11, [b'a']), 11: (12, [b'a', b'b']), 12: (0, [b'c'])}
    def scan(key, cursor, **kwargs):
        calls.append(cursor)
        nxt, identities = pages[cursor]
        return nxt, ({i: values[i] for i in identities} if kind == 'hash' else identities)
    client = read_client(type=lambda _: kind.encode(), hlen=lambda _: 3, scard=lambda _: 3,
        hscan=scan, sscan=scan, dump=lambda _: b'stable-dump', pttl=lambda _: -1)
    result = ValkeyBrowser('127.0.0.0/8')._read(client, b'demo:key', 1000)
    assert calls == [0, 11, 12]
    assert len(result['value']) == 3 and not result['truncated'] and result['editable']
    assert result['token'] == hashlib.sha256(b'stable-dump').hexdigest()
    calls.clear()
    result = ValkeyBrowser('127.0.0.0/8')._read(client, b'demo:key', 2)
    assert result['truncated'] and not result['editable'] and result['token'] is None
    assert len(result['value']) == 2


@pytest.mark.parametrize('kind', ['hash', 'set', 'list', 'zset'])
def test_large_member_preview_respects_byte_budget_and_never_dumps(kind):
    item = b'x' * (700 * 1024)
    client = read_client(type=lambda _: kind.encode(), hlen=lambda _: 2, scard=lambda _: 2,
        llen=lambda _: 2, zcard=lambda _: 2,
        hscan=lambda *a, **k: (0, {b'a': item, b'b': item}),
        sscan=lambda *a, **k: (0, [item, b'y' + item]),
        lrange=lambda *a: [item, item], zrange=lambda *a, **k: [(item, 1), (b'y'+item, 2)],
        dump=lambda _: pytest.fail('A truncated value must not be dumped'), pttl=lambda _: -1)
    result = ValkeyBrowser('127.0.0.0/8')._read(client, b'demo:key', 1000)
    assert len(json.dumps(result['value']).encode()) <= 1024 * 1024
    assert result['truncated'] and not result['editable'] and result['token'] is None


def test_scan_cursor_that_never_completes_is_bounded_and_not_editable():
    calls = []
    def scan(*args, **kwargs):
        calls.append(1)
        return 1, []
    client = read_client(type=lambda _: b'set', scard=lambda _: 1, sscan=scan,
        dump=lambda _: pytest.fail('Incomplete SCAN cannot have an edit token'), pttl=lambda _: -1)
    result = ValkeyBrowser('127.0.0.0/8')._read(client, b'demo:key', 1000)
    assert len(calls) == 128 and result['truncated'] and not result['editable']


def test_native_watch_retries_value_dump_race_instead_of_granting_stale_overwrite(redis_service, monkeypatch):
    port, secret, admin = redis_service
    connection, resource = models(port)
    admin.set('demo:key', 'old')
    browser = ValkeyBrowser('127.0.0.0/8')
    original = browser._read
    reads = []
    def raced(client, key, limit=100, cancelled=None):
        dump = client.dump
        def mutate_before_dump(target):
            if not reads:
                admin.set('demo:key', 'new')
            reads.append(1)
            return dump(target)
        monkeypatch.setattr(client, 'dump', mutate_before_dump)
        return original(client, key, limit, cancelled)
    monkeypatch.setattr(browser, '_read', raced)
    result = browser.execute(connection, resource, secret, 'keys.read', {'key': 'key', 'limit': 100}, Event())
    assert len(reads) == 2 and result['value'] == 'new' and result['editable']
    assert result['token'] == hashlib.sha256(admin.dump('demo:key')).hexdigest()


def test_native_repeated_mutations_fail_bounded_without_editable_result(redis_service, monkeypatch):
    port, secret, admin = redis_service
    connection, resource = models(port)
    admin.set('demo:key', '0')
    browser = ValkeyBrowser('127.0.0.0/8')
    original, reads = browser._read, []
    def raced(client, key, limit=100, cancelled=None):
        result = original(client, key, limit, cancelled)
        reads.append(1)
        admin.incr('demo:key')
        return result
    monkeypatch.setattr(browser, '_read', raced)
    with pytest.raises(DomainError, match='changed repeatedly'):
        browser.execute(connection, resource, secret, 'keys.read', {'key': 'key', 'limit': 100}, Event())
    assert len(reads) == 3


def test_native_expiry_before_exec_invalidates_snapshot(redis_service, monkeypatch):
    port, secret, admin = redis_service
    connection, resource = models(port)
    admin.set('demo:key', 'expires')
    browser = ValkeyBrowser('127.0.0.0/8')
    original, reads = browser._read, []
    def expire(client, key, limit=100, cancelled=None):
        value = original(client, key, limit, cancelled)
        if not reads:
            admin.pexpire('demo:key', 1)
            time.sleep(.02)
        reads.append(1)
        return value
    monkeypatch.setattr(browser, '_read', expire)
    value = browser.execute(connection, resource, secret, 'keys.read', {'key': 'key', 'limit': 100}, Event())
    assert len(reads) == 2 and value['type'] == 'none' and value['value'] is None and value['token'] is None


def test_native_ttl_zero_remains_supported(redis_service):
    port, secret, admin = redis_service
    connection, resource = models(port)
    browser = ValkeyBrowser('127.0.0.0/8')
    browser.execute(connection, resource, secret, 'keys.mutate', dict(key='ttl-zero', operation='replace',
        type='string', value='value', expectedToken=None, ttlSeconds=0, keepTTL=True), Event())
    assert not admin.exists('demo:ttl-zero')


@pytest.mark.parametrize('transactions', [[], ['+watch'], ['+watch', '+multi']])
def test_native_legacy_or_partial_acl_preview_cannot_be_edited(redis_service, transactions):
    port, _, admin = redis_service
    connection, resource = models(port)
    admin.set('demo:key', 'value')
    admin.execute_command('ACL', 'SETUSER', 'legacy', 'reset', 'on', '>qa-password', '~demo:*',
        '+@read', '+ping', *transactions)
    result = ValkeyBrowser('127.0.0.0/8').execute(connection, resource,
        json.dumps({'user': 'legacy', 'password': 'qa-password'}),
        'keys.read', {'key': 'key', 'limit': 100}, Event())
    assert result['value'] == 'value' and result['editable'] is False and result['token'] is None


def test_new_native_read_grant_supports_snapshot_but_cannot_write_or_escape_namespace(redis_service):
    port, secret, admin = redis_service
    connection, resource = models(port)
    admin.set('demo:key', 'value')
    administration = connection.model_copy(update={'purpose': 'administration'})
    NativeAdministration('127.0.0.0/8').kv_grant(administration, secret, resource, 'reader', 'qa-password', 'read')
    result = ValkeyBrowser('127.0.0.0/8').execute(connection, resource,
        json.dumps({'user': 'reader', 'password': 'qa-password'}),
        'keys.read', {'key': 'key', 'limit': 100}, Event())
    assert result['editable'] and result['token']
    client = redis.Redis(host='127.0.0.1', port=port, username='reader', password='qa-password')
    try:
        with pytest.raises(redis.ResponseError):
            client.set('demo:key', 'forbidden')
        with pytest.raises(redis.ResponseError):
            client.delete('demo:key')
        with pytest.raises(redis.ResponseError):
            client.get('other:hidden')
        with client.pipeline() as pipe:
            pipe.multi()
            pipe.set('demo:key', 'forbidden')
            with pytest.raises(redis.ResponseError):
                pipe.execute()
    finally:
        client.close()
    assert admin.get('demo:key') == b'value'


def test_non_snapshot_permission_errors_are_never_successful_fallback(redis_service):
    port, _, admin = redis_service
    connection, resource = models(port)
    admin.set('demo:key', 'value')
    admin.execute_command('ACL', 'SETUSER', 'broken', 'reset', 'on', '>qa-password', '~demo:*',
        '+@read', '+watch', '+multi', '+exec', '+unwatch', '+discard', '-dump')
    with pytest.raises(redis.exceptions.NoPermissionError):
        ValkeyBrowser('127.0.0.0/8').execute(connection, resource,
            json.dumps({'user': 'broken', 'password': 'qa-password'}),
            'keys.read', {'key': 'key', 'limit': 100}, Event())


@pytest.mark.parametrize('error', [redis.ConnectionError('unavailable'), ValueError('invalid serialized data')])
def test_transport_and_serialization_errors_never_become_successful_fallback(error):
    class Pipe:
        connection = None
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def watch(self, key):
            raise error
    client = SimpleNamespace(pipeline=Pipe)
    with pytest.raises(type(error)) as raised:
        ValkeyBrowser('127.0.0.0/8')._snapshot(client, b'demo:key', 100, Event())
    assert raised.value is error


def test_native_hash_and_set_above_single_scan_page_return_every_item(redis_service):
    port, secret, admin = redis_service
    connection, resource = models(port)
    values = {str(i): 'x'*50 for i in range(900)}
    admin.hset('demo:hash', mapping=values)
    admin.sadd('demo:set', *values)
    browser = ValkeyBrowser('127.0.0.0/8')
    for key in ('hash', 'set'):
        result = browser.execute(connection, resource, secret, 'keys.read', {'key': key, 'limit': 1000}, Event())
        assert len(result['value']) == 900 and result['size'] == 900
        assert result['editable'] and not result['truncated']
