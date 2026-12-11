"""Bounded, reusable Valkey cache. No credentials enter errors or logs."""

import base64
import ipaddress
import json
import os
import re
import stat
import threading
import time

import redis
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from redis.backoff import NoBackoff
from redis.retry import Retry

from agent.src.infrastructure.tracing import span
from platform_backend.common.cache import CacheUnavailable, NullCache

_TIMEOUT = 0.1
_MAX_VALUE_BYTES = 1024 * 1024


def identity_snapshot_sealer(encryption_key):
    if not encryption_key:
        return None
    material = base64.urlsafe_b64decode(encryption_key.encode())
    if len(material) != 32:
        raise ValueError('Invalid platform encryption key')
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=b'platform.identity.snapshot-cache.v1').derive(material)
    return Fernet(base64.urlsafe_b64encode(key))


def _credentials(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                or info.st_uid not in (0, os.geteuid()) or info.st_size > 16384):
            raise ValueError('Invalid cache credential file')
        data = stream.read(16385)
    if len(data) > 16384:
        raise ValueError('Invalid cache credential file')
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError('Invalid cache credential file')
    return value


def _endpoint(host, port, networks):
    # Literal IPs avoid unbounded DNS and rebinding to an unapproved endpoint.
    address = ipaddress.ip_address(host)
    if (not address.is_private or address.is_unspecified
            or address.is_multicast or address.is_link_local
            or not any(address in network for network in networks)
            or type(port) is not int or not 1 <= port <= 65535):
        raise ValueError('Invalid cache endpoint')
    return str(address), port


class RedisCache:
    enabled = True

    def __init__(self, client, *, namespace='platform-cache', peers=(), clock=time.monotonic):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', namespace):
            raise ValueError('Invalid cache namespace')
        self._client, self._peers = client, tuple(peers)
        self._namespace, self._clock = namespace + ':', clock
        self._lock = threading.Lock()
        self._unavailable_until, self._closed = 0.0, False

    def _key(self, key):
        if (not isinstance(key, str) or not key.startswith(self._namespace)
                or len(key) > 512 or not re.fullmatch(r'[A-Za-z0-9_:-]+', key)):
            raise CacheUnavailable('Invalid cache key')
        return key

    def _call(self, operation, command):
        with self._lock:
            if self._closed or self._clock() < self._unavailable_until:
                raise CacheUnavailable('Cache unavailable')
        attributes = {'db.system.name': 'valkey', 'db.operation.name': command}
        options = getattr(self._client.connection_pool, 'connection_kwargs', {})
        if isinstance(options, dict):
            for source, target in (('host', 'server.address'), ('port', 'server.port')):
                if isinstance(options.get(source), (str, int)):
                    attributes[target] = options[source]
        # Catch inside the span: transport errors may contain private server
        # messages. Traces receive only the sanitized cache failure.
        with span('valkey cache ' + command, attributes=attributes):
            try:
                return operation()
            except (redis.RedisError, OSError, ValueError, TypeError, RecursionError):
                with self._lock:
                    self._unavailable_until = self._clock() + 1.0
                raise CacheUnavailable('Cache unavailable') from None

    def get(self, key):
        key = self._key(key)
        value = self._call(lambda: self._client.get(key), 'GET')
        if value is not None and (not isinstance(value, bytes) or len(value) > _MAX_VALUE_BYTES):
            raise CacheUnavailable('Invalid cache response')
        return value

    def set(self, key, value, ttl_seconds):
        key = self._key(key)
        if (not isinstance(value, bytes) or len(value) > _MAX_VALUE_BYTES
                or type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400):
            raise CacheUnavailable('Invalid cache value')
        result = self._call(lambda: self._client.set(key, value, ex=ttl_seconds), 'SET')
        if result is not True:
            raise CacheUnavailable('Invalid cache response')

    def delete(self, key):
        key = self._key(key)
        result = self._call(lambda: self._client.delete(key), 'DEL')
        if type(result) is not int or result < 0:
            raise CacheUnavailable('Invalid cache response')

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        for client in (self._client, *self._peers):
            try:
                client.close()
            except (redis.RedisError, OSError):
                pass
            try:
                client.connection_pool.disconnect()
            except (redis.RedisError, OSError):
                pass


def create_cache(settings):
    """Invalid/unavailable optional cache configuration never disables login."""
    if not settings.cache_enabled:
        return NullCache('disabled')
    if not settings.encryption_key:
        return NullCache('missing_encryption_key')
    if not settings.cache_credentials_file:
        return NullCache('missing_credentials_file')
    try:
        identity_snapshot_sealer(settings.encryption_key)
        config = _credentials(settings.cache_credentials_file)
        networks = [ipaddress.ip_network(n.strip())
                    for n in settings.data_allowed_networks.split(',') if n.strip()]
        host, port = _endpoint(config['host'], config['port'], networks)
        namespace = config.get('namespace', 'platform-cache')
        # Current shared consumers use this ACL prefix. Do not silently mark a
        # mismatched prefix as enabled while every cache request is rejected.
        if namespace != 'platform-cache':
            raise ValueError('Invalid cache namespace')
        user, password = config['user'], config['password']
        if not isinstance(user, str) or not user or not isinstance(password, str) or not password:
            raise ValueError('Invalid cache credential')
        options = dict(username=user, password=password, socket_connect_timeout=_TIMEOUT,
                       socket_timeout=_TIMEOUT, max_connections=16,
                       retry=Retry(NoBackoff(), 0), retry_on_timeout=False,
                       retry_on_error=[], decode_responses=False)
        sentinel_hosts = config.get('sentinelHosts', [])
        if not isinstance(sentinel_hosts, list) or len(sentinel_hosts) > 3:
            raise ValueError('Invalid cache sentinel endpoints')
        if sentinel_hosts:
            from redis.sentinel import Sentinel, SentinelManagedConnection
            endpoints = [_endpoint(peer, config['sentinelPort'], networks)
                         for peer in sentinel_hosts]
            if len(set(endpoints)) != len(endpoints):
                raise ValueError('Invalid cache sentinel endpoints')
            approved_masters = {_endpoint(peer, port, networks) for peer in sentinel_hosts}
            if (host, port) not in approved_masters:
                raise ValueError('Invalid cache sentinel endpoints')
            name, discovery = config['sentinelName'], config['sentinelPassword']
            if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', name)
                    or not isinstance(discovery, str) or not discovery):
                raise ValueError('Invalid cache sentinel credential')

            class ApprovedConnection(SentinelManagedConnection):
                def connect_to(self, address):
                    endpoint = _endpoint(address[0], address[1], networks)
                    if endpoint not in approved_masters:
                        raise ValueError('Invalid cache master endpoint')
                    return super().connect_to(endpoint)

            sentinel = Sentinel(endpoints, sentinel_kwargs={
                **options, 'username': 'discover', 'password': discovery,
            }, **options)
            client = sentinel.master_for(name, connection_class=ApprovedConnection)
            return RedisCache(client, namespace=namespace, peers=sentinel.sentinels)
        pool = redis.ConnectionPool(host=host, port=port, **options)
        return RedisCache(redis.Redis(connection_pool=pool), namespace=namespace)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, redis.RedisError):
        return NullCache('invalid_configuration')
