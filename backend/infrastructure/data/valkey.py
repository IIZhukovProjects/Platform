"""Redis-protocol browser with namespace boundaries and optimistic atomic edits."""

import base64
import hashlib
import json
import ssl
import redis
from platform_backend.common.errors import DomainError
from platform_backend.modules.data.key_search import key_regex
from .network import NetworkPolicy
from .traced_drivers import TracedRedis


def text(value):
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return {"type": "bytes", "base64": base64.b64encode(value).decode()}
    if isinstance(value, (list, tuple)):
        return [text(v) for v in value]
    return value


class ValkeyBrowser:
    def __init__(self, networks):
        self.policy = NetworkPolicy(networks)

    def client(self, connection, credential):
        credentials = json.loads(credential)
        address = self.policy.address(connection.host, connection.port)
        if connection.sentinelHosts:
            from redis.sentinel import Sentinel, SentinelManagedConnection

            policy = self.policy

            class Managed(SentinelManagedConnection):
                def _connect(inner):
                    inner.host = policy.address(inner.host, inner.port)
                    return super()._connect()

            endpoints = [
                (
                    self.policy.address(host, connection.sentinelPort),
                    connection.sentinelPort,
                )
                for host in connection.sentinelHosts
            ]
            sentinel = Sentinel(
                endpoints,
                sentinel_kwargs={
                    "username": "discover",
                    "password": credentials.get(
                        "discoveryPassword", credentials.get("sentinelPassword")
                    ),
                    "socket_timeout": 5,
                },
                socket_timeout=10,
                socket_connect_timeout=5,
                username=credentials.get("user"),
                password=credentials["password"],
            )

            class SentinelClient(TracedRedis):
                def close(inner):
                    super().close()
                    manager = getattr(inner, "_sentinel_manager", None)
                    if manager:
                        for peer in manager.sentinels:
                            peer.close()
                            peer.connection_pool.disconnect()

            result = sentinel.master_for(
                connection.sentinelName,
                connection_class=Managed,
                redis_class=SentinelClient,
            )
            result._sentinel_manager = sentinel
            return result
        # Keep hostname for TLS validation while pinning the socket destination.
        if connection.tlsMode != "disable":

            class Pinned(redis.SSLConnection):
                def _connect(inner):
                    original = inner.host
                    inner.host = address
                    try:
                        sock = redis.Connection._connect(inner)
                    finally:
                        inner.host = original
                    try:
                        return inner._wrap_socket_with_ssl(sock)
                    except BaseException:
                        sock.close()
                        raise

            pool = redis.ConnectionPool(
                connection_class=Pinned,
                host=connection.host,
                port=connection.port,
                username=credentials.get("user"),
                password=credentials["password"],
                socket_timeout=10,
                socket_connect_timeout=5,
                ssl_cert_reqs=ssl.CERT_REQUIRED
                if connection.tlsMode == "verify-full"
                else ssl.CERT_NONE,
                ssl_check_hostname=connection.tlsMode == "verify-full",
            )
        else:
            pool = redis.ConnectionPool(
                host=address,
                port=connection.port,
                username=credentials.get("user"),
                password=credentials["password"],
                socket_timeout=10,
                socket_connect_timeout=5,
            )
        return TracedRedis(connection_pool=pool)

    def _key(self, resource, key):
        if not key or len(key.encode()) > 1024 or "\x00" in key:
            raise DomainError("invalid_input", "Invalid key")
        return (resource.name + ":" + key).encode()

    def _read(self, client, key, limit=100):
        kind = client.type(key).decode()
        if kind == "none":
            return {
                "type": "none",
                "value": None,
                "ttlMs": -2,
                "token": None,
                "editable": True,
                "truncated": False,
            }
        sizes = {
            "string": client.strlen,
            "hash": client.hlen,
            "list": client.llen,
            "set": client.scard,
            "zset": client.zcard,
        }
        if kind not in sizes:
            return {"type": kind, "value": None, "editable": False, "truncated": True}
        size = sizes[kind](key)
        truncated = size > (65536 if kind == "string" else limit)
        if kind == "string":
            val = client.getrange(key, 0, 65535)
        elif kind == "hash":
            val = list(client.hscan(key, 0, count=limit)[1].items())[:limit]
        elif kind == "list":
            val = client.lrange(key, 0, limit - 1)
        elif kind == "set":
            val = client.sscan(key, 0, count=limit)[1][:limit]
        else:
            val = client.zrange(key, 0, limit - 1, withscores=True)
        raw = (
            client.dump(key)
            if not truncated and (kind == "string" or size <= 1000)
            else None
        )
        if raw and len(raw) > 1024 * 1024:
            raw = None
        return {
            "type": kind,
            "value": text(val),
            "ttlMs": client.pttl(key),
            "token": hashlib.sha256(raw).hexdigest() if raw else None,
            "editable": raw is not None,
            "truncated": truncated,
            "size": size,
        }

    def execute(self, connection, resource, credential, action, request, cancelled):
        client = self.client(connection, credential)
        try:
            if cancelled.is_set():
                raise DomainError("conflict", "Operation cancelled")
            if action == "keys.scan":
                return self._scan(client, resource.name, request, cancelled)
            key = self._key(resource, request["key"])
            if action == "keys.read":
                return {
                    "key": request["key"],
                    **self._read(client, key, request["limit"]),
                }
            if action != "keys.mutate":
                raise DomainError("invalid_input", "Unsupported KV operation")
            with client.pipeline() as pipe:
                pipe.watch(key)
                before = self._read(pipe, key, 1000)
                if before.get("token") != request.get(
                    "expectedToken"
                ) or not before.get("editable"):
                    raise DomainError("conflict", "Key changed or is too large to edit")
                ttl = before.get("ttlMs", -1) if request["keepTTL"] else -1
                if request.get("ttlSeconds") is not None:
                    ttl = request["ttlSeconds"] * 1000
                pipe.multi()
                pipe.delete(key)
                if request["operation"] != "delete":
                    kind = request["type"]
                    val = request["value"]
                    if kind == "string":
                        pipe.set(key, val)
                    elif kind == "hash" and val:
                        pipe.hset(key, mapping=val)
                    elif kind == "list" and val:
                        pipe.rpush(key, *val)
                    elif kind == "set" and val:
                        pipe.sadd(key, *val)
                    elif kind == "zset" and val:
                        pipe.zadd(key, val)
                    if ttl >= 0:
                        pipe.pexpire(key, ttl)
                if cancelled.is_set():
                    raise DomainError("conflict", "Operation cancelled before commit")
                pipe.execute()
            return {"affectedRows": 1}
        except redis.WatchError:
            raise DomainError(
                "conflict", "Key changed; reload before editing"
            ) from None
        finally:
            client.close()
            client.connection_pool.disconnect()

    def _scan(self, client, namespace, request, cancelled):
        prefix = (namespace + ":").encode()
        glob_prefix = "".join("\\" + c if c in "*?[]\\" else c for c in namespace)
        pattern = request.get("regex")
        expression = key_regex(pattern) if pattern else None
        cursor = request["cursor"]
        matches = {}
        for _ in range(12 if expression else 1):
            if cancelled.is_set():
                raise DomainError("conflict", "Operation cancelled")
            cursor, keys = client.scan(
                cursor=cursor, match=glob_prefix + ":" + request["pattern"],
                count=request["limit"],
            )
            for key in keys:
                if not key.startswith(prefix):
                    continue
                suffix = text(key[len(prefix):])
                if not expression or (isinstance(suffix, str) and expression.search(suffix)):
                    matches[key] = suffix
            if matches or not cursor:
                break
        columns = [{"name": "key"}]
        rows = [[suffix] for suffix in matches.values()]
        if request.get("includeValues"):
            columns.extend({"name": name} for name in ("type", "value"))
            with client.pipeline(transaction=False) as pipeline:
                for key in matches:
                    pipeline.type(key)
                kinds = [kind.decode() for kind in pipeline.execute()]
                for key, kind in zip(matches, kinds):
                    if kind == "string":
                        pipeline.getrange(key, 0, 256)
                previews = iter(pipeline.execute(raise_on_error=False))
            for row, kind in zip(rows, kinds):
                preview = next(previews) if kind == "string" else None
                if isinstance(preview, bytes):
                    snippet = text(preview[:256])
                    if len(preview) > 256 and isinstance(snippet, str):
                        snippet += "…"
                else:
                    snippet = None
                row.extend((kind, snippet))
        return {"columns": columns, "rows": rows, "cursor": str(cursor), "truncated": bool(cursor)}
