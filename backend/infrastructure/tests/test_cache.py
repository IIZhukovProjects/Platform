"""Cache failures cannot become authentication failures or disclose secrets."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
import redis
from cryptography.fernet import Fernet, InvalidToken

from platform_backend.common.cache import CacheUnavailable, NullCache
from platform_backend.infrastructure.cache import (
    RedisCache, create_cache, identity_snapshot_sealer,
)
from platform_backend.settings import Settings
from platform_backend.infrastructure.tests.test_native_data import redis_service


KEY = 'platform-cache:identity:v1:abc'


class Client:
    def __init__(self):
        self.calls, self.values, self.closes, self.disconnects = [], {}, 0, 0
        self.connection_pool = SimpleNamespace(disconnect=self.disconnect)

    def disconnect(self):
        self.disconnects += 1

    def get(self, key):
        self.calls.append(('get', key))
        return self.values.get(key)

    def set(self, key, value, *, ex):
        self.calls.append(('set', key, ex))
        self.values[key] = value
        return True

    def delete(self, key):
        self.calls.append(('delete', key))
        return int(self.values.pop(key, None) is not None)

    def close(self):
        self.closes += 1


def configured(tmp_path, **overrides):
    value = dict(host='10.77.0.5', port=28000, user='cache-user',
                 password='private-password', namespace='platform-cache')
    value.update(overrides)
    path = tmp_path / 'cache.json'
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    settings = Settings(cache_enabled=True, cache_credentials_file=str(path),
                        encryption_key=Fernet.generate_key().decode())
    return settings, path


def test_pool_is_reused_and_bounded(tmp_path, monkeypatch):
    settings, _ = configured(tmp_path)
    caches = []
    real_pool = redis.ConnectionPool
    pools = []

    def pool(**options):
        result = real_pool(**options)
        pools.append(result)
        return result

    def client(*, connection_pool):
        result = Client()
        result.pool = connection_pool
        caches.append(result)
        return result

    monkeypatch.setattr(redis, 'ConnectionPool', pool)
    monkeypatch.setattr(redis, 'Redis', client)
    cache = create_cache(settings)
    assert isinstance(cache, RedisCache)
    for _ in range(3):
        assert cache.get(KEY) is None
        cache.set(KEY, b'signed-value', 300)
        assert cache.get(KEY) == b'signed-value'
        cache.delete(KEY)
    assert len(pools) == len(caches) == 1
    options = pools[0].connection_kwargs
    assert options['socket_connect_timeout'] == options['socket_timeout'] == 0.1
    assert options['retry_on_timeout'] is False
    assert options['retry_on_error'] == []
    assert options['retry']._retries == 0
    assert options['decode_responses'] is False
    assert pools[0].max_connections == 16
    cache.close()
    cache.close()
    assert caches[0].closes == caches[0].disconnects == 1
    with pytest.raises(CacheUnavailable):
        cache.get(KEY)


def test_outage_circuit_and_errors_do_not_disclose_values(caplog):
    client = Client()
    now = [1.0]
    attempts = []

    def fail(key):
        attempts.append(key)
        raise redis.ConnectionError('redis://secret-user:secret-password@host/' + key)

    client.get = fail
    cache = RedisCache(client, clock=lambda: now[0])
    for _ in range(2):
        with pytest.raises(CacheUnavailable) as error:
            cache.get(KEY)
        assert str(error.value) == 'Cache unavailable'
        assert error.value.__context__ is None or error.value.__suppress_context__
    assert len(attempts) == 1
    now[0] += 1.01
    client.get = lambda key: b'recovered'
    assert cache.get(KEY) == b'recovered'
    assert caplog.text == ''


@pytest.mark.parametrize('bad', ['decoded-string', 1, {}, b'x' * (1024 * 1024 + 1)])
def test_corrupt_response_is_unavailable(bad):
    client = Client()
    client.values[KEY] = bad
    with pytest.raises(CacheUnavailable, match='Invalid cache response'):
        RedisCache(client).get(KEY)


def test_namespace_ttl_value_bounds():
    client = Client()
    cache = RedisCache(client)
    for key in ('other:key', 'platform-cache:bad\nkey', 'platform-cache:' + 'a' * 513):
        with pytest.raises(CacheUnavailable):
            cache.get(key)
    for ttl in (0, -1, True, 86401):
        with pytest.raises(CacheUnavailable):
            cache.set(KEY, b'value', ttl)
    with pytest.raises(CacheUnavailable):
        cache.set(KEY, b'x' * (1024 * 1024 + 1), 300)
    assert client.calls == []


@pytest.mark.parametrize('host', ['185.244.43.130', '169.254.169.254', '0.0.0.0',
                                  '224.0.0.1', 'localhost', 'example.org'])
def test_disallowed_endpoint_disables_cache(tmp_path, host):
    settings, _ = configured(tmp_path, host=host)
    assert isinstance(create_cache(settings), NullCache)


def test_disabled_and_missing_configuration_do_not_open_file(monkeypatch):
    def forbidden(*args):
        pytest.fail('Disabled cache must not open credentials')

    monkeypatch.setattr('platform_backend.infrastructure.cache._credentials', forbidden)
    for settings in (Settings(), Settings(cache_enabled=True),
                     Settings(cache_enabled=True, cache_credentials_file='/missing')):
        cache = create_cache(settings)
        assert cache.get(KEY) is None
        cache.set(KEY, b'value', 300)
        cache.delete(KEY)
        cache.close()


def test_unsafe_credential_files_and_bad_key_fall_back(tmp_path):
    settings, path = configured(tmp_path)
    path.chmod(0o644)
    assert isinstance(create_cache(settings), NullCache)
    path.chmod(0o600)
    target = tmp_path / 'link'
    target.symlink_to(path)
    settings = Settings(cache_enabled=True, cache_credentials_file=str(target),
                        encryption_key=settings.encryption_key)
    assert isinstance(create_cache(settings), NullCache)
    path.write_text('{bad json')
    settings = Settings(cache_enabled=True, cache_credentials_file=str(path),
                        encryption_key=settings.encryption_key)
    assert isinstance(create_cache(settings), NullCache)
    settings, _ = configured(tmp_path)
    settings = Settings(cache_enabled=True, cache_credentials_file=str(path),
                        encryption_key='bad-key')
    assert isinstance(create_cache(settings), NullCache)


def test_recursive_config_disables_cache_and_public_network_is_never_used(tmp_path):
    settings, path = configured(tmp_path)
    path.write_text('[' * 3000 + '0' + ']' * 3000)
    assert isinstance(create_cache(settings), NullCache)
    settings, _ = configured(tmp_path, host='185.244.43.130')
    settings = replace(settings, data_allowed_networks='0.0.0.0/0')
    assert isinstance(create_cache(settings), NullCache)


def test_wrong_acl_prefix_and_owner_executable_file_are_disabled(tmp_path):
    settings, _ = configured(tmp_path, namespace='different-prefix')
    assert isinstance(create_cache(settings), NullCache)
    settings, path = configured(tmp_path)
    path.chmod(0o700)
    assert isinstance(create_cache(settings), NullCache)


def test_sealer_uses_separate_stable_domain_key():
    master = Fernet.generate_key()
    first = identity_snapshot_sealer(master.decode())
    token = first.encrypt(b'projection')
    assert identity_snapshot_sealer(master.decode()).decrypt(token) == b'projection'
    with pytest.raises(InvalidToken):
        Fernet(master).decrypt(token)
    assert identity_snapshot_sealer(None) is None


def test_sentinel_pool_bounds_and_discovery_endpoint_validation(tmp_path):
    settings, _ = configured(tmp_path, sentinelHosts=['10.77.0.5', '10.77.0.6', '10.77.0.7'],
                             sentinelPort=28001, sentinelName='dc_test',
                             sentinelPassword='private-discovery-password')
    cache = create_cache(settings)
    assert isinstance(cache, RedisCache)
    pool = cache._client.connection_pool
    assert pool.max_connections == 16
    assert pool.connection_kwargs['socket_timeout'] == 0.1
    connection = pool.connection_class(**pool.connection_kwargs)
    with pytest.raises(ValueError, match='Invalid cache'):
        connection.connect_to(('185.244.43.130', 28000))
    with pytest.raises(ValueError, match='Invalid cache'):
        connection.connect_to(('10.77.0.5', 8000))
    assert len(cache._peers) == 3
    assert all(peer.connection_pool.max_connections == 16 for peer in cache._peers)
    for peer in cache._peers:
        options = peer.connection_pool.connection_kwargs
        assert options['socket_timeout'] == options['socket_connect_timeout'] == 0.1
        assert options['retry']._retries == 0
    cache.close()


def test_sentinel_discovery_has_three_bounded_attempts_and_then_circuit(tmp_path, monkeypatch):
    settings, _ = configured(tmp_path, sentinelHosts=['10.77.0.5', '10.77.0.6', '10.77.0.7'],
                             sentinelPort=28001, sentinelName='dc_test',
                             sentinelPassword='private-discovery-password')
    cache = create_cache(settings)
    attempts = []

    def unavailable():
        attempts.append(True)
        raise redis.TimeoutError('private-discovery-password')

    for peer in cache._peers:
        monkeypatch.setattr(peer, 'sentinel_masters', unavailable)
    try:
        for _ in range(2):
            with pytest.raises(CacheUnavailable, match='^Cache unavailable$'):
                cache.get(KEY)
        # Discovery visits each configured endpoint once, retries=0; a second
        # request immediately uses the circuit instead of retrying discovery.
        assert len(attempts) == 3
    finally:
        cache.close()


def test_settings_hide_secret_path():
    settings = Settings.load({'PLATFORM_CACHE_ENABLED': 'true',
                              'PLATFORM_CACHE_CREDENTIALS_FILE': '/private/cache.json'})
    assert settings.cache_enabled and settings.cache_credentials_file == '/private/cache.json'
    assert '/private/cache.json' not in repr(settings)


def test_real_redis_namespace_ttl_reuse_and_shutdown(tmp_path, redis_service):
    port, _, admin = redis_service
    admin.execute_command('ACL', 'SETUSER', 'cache-user', 'reset', 'on',
                          '>qa-local-only-cache', '~platform-cache:*',
                          '+get', '+set', '+del', '+ping', '+client|setinfo',
                          '+client|setname')
    settings, _ = configured(tmp_path, host='127.0.0.1', port=port,
                             password='qa-local-only-cache')
    settings = replace(settings, data_allowed_networks='127.0.0.0/8')
    cache = create_cache(settings)
    try:
        cache.set(KEY, b'signed-value', 300)
        assert cache.get(KEY) == b'signed-value'
        assert 0 < admin.ttl(KEY) <= 300
        for _ in range(10):
            assert cache.get(KEY) == b'signed-value'
        assert len(cache._client.connection_pool._available_connections) == 1
        assert not cache._client.connection_pool._in_use_connections
        with pytest.raises(redis.ResponseError):
            cache._client.set('other:key', b'forbidden')
        cache.delete(KEY)
        assert cache.get(KEY) is None
        admin.execute_command('ACL', 'SETUSER', 'cache-user', 'off')
        admin.execute_command('CLIENT', 'KILL', 'USER', 'cache-user')
        with pytest.raises(CacheUnavailable):
            cache.get(KEY)
    finally:
        cache.close()


def test_app_wiring_and_shutdown(store, monkeypatch):
    from fastapi.testclient import TestClient
    from platform_backend.app import create_app

    client = Client()
    cache = RedisCache(client)
    monkeypatch.setattr('platform_backend.app.create_cache', lambda settings: cache)
    settings = replace(store.config, cache_enabled=True,
                       encryption_key=Fernet.generate_key().decode())
    app = create_app(store, settings=settings)
    assert app.state.cache is cache
    assert app.state.identity.sessions.security_cache.cache is cache
    with TestClient(app):
        pass
    assert client.closes == client.disconnects == 1


def test_app_configured_without_key_keeps_database_path(store):
    from platform_backend.app import create_app

    app = create_app(store, settings=replace(store.config, cache_enabled=True,
                                           encryption_key=None))
    assert isinstance(app.state.cache, NullCache)
    assert app.state.cache.disabled_reason == 'missing_encryption_key'
    assert app.state.identity.sessions.security_cache is None


# Reuse the repository's isolated SQLite Store fixture; no production DB access.
from platform_backend.api.tests.support import store


def test_cache_network_spans_exclude_credentials_keys_values_and_private_errors(monkeypatch):
    from contextlib import contextmanager
    observed = []

    @contextmanager
    def recorded(name, *, attributes):
        record = dict(name=name, attributes=attributes)
        observed.append(record)
        try:
            yield
        except Exception as exc:
            record['error'] = str(exc)
            raise

    monkeypatch.setattr('platform_backend.infrastructure.cache.span', recorded)
    client = Client()
    client.connection_pool.connection_kwargs = dict(host='10.77.0.5', port=28032,
        username='private-user', password='private-password')
    cache = RedisCache(client)
    cache.set(KEY, b'private-payload', 300)
    assert cache.get(KEY) == b'private-payload'
    cache.delete(KEY)
    def failure(key):
        raise redis.ConnectionError('private-password private-payload')
    client.get = failure
    with pytest.raises(CacheUnavailable):
        cache.get(KEY)
    assert [r['attributes']['db.operation.name'] for r in observed] == ['SET', 'GET', 'DEL', 'GET']
    assert observed[-1]['error'] == 'Cache unavailable'
    text = json.dumps(observed)
    for private in (KEY, 'private-user', 'private-password', 'private-payload'):
        assert private not in text
    assert observed[0]['attributes']['server.address'] == '10.77.0.5'
    assert observed[0]['attributes']['server.port'] == 28032
