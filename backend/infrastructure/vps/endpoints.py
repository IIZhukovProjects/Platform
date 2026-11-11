"""Instance-owned SSH relays with injected credential lookup and explicit shutdown."""

from contextlib import contextmanager
from contextvars import ContextVar
import threading
from urllib.parse import urlsplit, urlunsplit
from platform_backend.infrastructure.tunnel import Tunnel
from platform_backend.infrastructure.ssh import connect_ssh
from platform_backend.infrastructure.execution import checkpoint


class AgentEndpointResolver:
    def __init__(self, lookup, *, enabled=False, connector=connect_ssh):
        self.lookup, self.enabled, self.connector = lookup, enabled, connector
        self._lock, self._tunnels = threading.RLock(), {}
        self._closed = False

    def resolve(self, url):
        checkpoint()
        parsed = urlsplit(url)
        if (
            parsed.scheme != "http"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Only enrolled private HTTP endpoints can use SSH relay")
        key = (parsed.hostname, parsed.port or 80)
        with self._lock:
            if self._closed:
                raise RuntimeError("Agent endpoint resolver is closed")
            tunnel = self._tunnels.get(key)
            if tunnel is None or not tunnel.active():
                if tunnel:
                    tunnel.close()
                credentials, state_dir = self.lookup(url)
                client, _ = self.connector(credentials, state_dir)
                try:
                    tunnel = Tunnel(client, key)
                except Exception:
                    client.close()
                    raise
                self._tunnels[key] = tunnel
            return urlunsplit(
                (
                    "http",
                    "127.0.0.1:" + str(tunnel.server.server_address[1]),
                    parsed.path,
                    "",
                    "",
                )
            )

    def invalidate(self, url):
        parsed = urlsplit(url)
        with self._lock:
            tunnel = self._tunnels.pop((parsed.hostname, parsed.port or 80), None)
            if tunnel:
                tunnel.close()

    def close(self):
        with self._lock:
            self._closed = True
            for tunnel in self._tunnels.values():
                tunnel.close()
            self._tunnels.clear()


_resolver = ContextVar("agent_endpoint_resolver", default=None)


@contextmanager
def resolver_scope(resolver):
    token = _resolver.set(resolver)
    try:
        yield
    finally:
        _resolver.reset(token)


def fallback_enabled():
    resolver = _resolver.get()
    return resolver is not None and resolver.enabled


def resolve_agent_endpoint(url):
    resolver = _resolver.get()
    if resolver is None or not resolver.enabled:
        raise RuntimeError("SSH fallback is not configured")
    return resolver.resolve(url)


def invalidate_agent_endpoint(url):
    resolver = _resolver.get()
    if resolver is not None:
        resolver.invalidate(url)
