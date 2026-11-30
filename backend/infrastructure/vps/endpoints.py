"""Instance-owned SSH relays with injected credential lookup and explicit shutdown."""

from contextlib import contextmanager
from contextvars import ContextVar
import threading
import time
from urllib.parse import urlsplit, urlunsplit
from platform_backend.infrastructure.tunnel import Tunnel
from platform_backend.infrastructure.ssh import connect_ssh
from platform_backend.infrastructure.execution import checkpoint


class AgentEndpointResolver:
    def __init__(self, lookup, *, enabled=False, connector=connect_ssh, control_lookup=None):
        self.lookup, self.enabled, self.connector = lookup, enabled, connector
        self.control_lookup=control_lookup
        self._route_meta={}
        self._lock, self._tunnels = threading.RLock(), {}
        self._closed = False

    def allows(self,url=None):
        return bool(self.enabled or url and self.control_lookup and self.control_lookup.configured(url))

    def prefers_control(self,url):
        # An explicitly assigned management hop must not depend on a successful
        # direct request (or wait for a failed POST) before it can be used.
        return bool(self.control_lookup and self.control_lookup.configured(url))

    def mode(self,url):
        parsed=urlsplit(url)
        return self._route_meta.get((parsed.hostname,parsed.port or 80),{}).get("mode","ssh-tunnel")

    def resolve_control(self,url,key,parsed):
        try:
            plans=self.control_lookup.routes(url)
            cached=self._route_meta.get(key,{})
            plans=sorted(plans,key=lambda p:p.fingerprint!=cached.get("fingerprint"))
            for plan in plans[:3]:
                checkpoint()
                tunnel=self._tunnels.get(key)
                fresh=tunnel is None or not tunnel.active() or cached.get("fingerprint")!=plan.fingerprint
                try:
                    if fresh:
                        if tunnel:tunnel.close()
                        self._tunnels.pop(key,None);self._route_meta.pop(key,None)
                        client,_=self.connector(plan.credentials,plan.state_dir)
                        try:tunnel=Tunnel(client,plan.target)
                        except Exception:client.close();raise
                        self._tunnels[key]=tunnel
                    endpoint=urlunsplit(("http","127.0.0.1:"+str(tunnel.server.server_address[1]),parsed.path,"",""))
                    if fresh or plan.valid_until<=time.time():plan.verify(endpoint)
                    checkpoint()
                    self._route_meta[key]={"fingerprint":plan.fingerprint,"mode":plan.mode}
                    return endpoint
                except Exception:
                    if tunnel:tunnel.close()
                    self._tunnels.pop(key,None);self._route_meta.pop(key,None)
            raise RuntimeError("No verified assigned agent control gateway is reachable")
        except BaseException:
            tunnel=self._tunnels.pop(key,None)
            if tunnel:tunnel.close()
            self._route_meta.pop(key,None)
            raise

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
            if self.control_lookup and self.control_lookup.configured(url):
                return self.resolve_control(url,key,parsed)
            if not self.enabled:raise RuntimeError("SSH fallback is not configured for this agent")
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
            key=(parsed.hostname,parsed.port or 80)
            self._route_meta.pop(key,None)
            tunnel = self._tunnels.pop(key, None)
            if tunnel:
                tunnel.close()

    def close(self):
        with self._lock:
            self._closed = True
            for tunnel in self._tunnels.values():
                tunnel.close()
            self._tunnels.clear()
            self._route_meta.clear()


_resolver = ContextVar("agent_endpoint_resolver", default=None)


@contextmanager
def resolver_scope(resolver):
    token = _resolver.set(resolver)
    try:
        yield
    finally:
        _resolver.reset(token)


def fallback_enabled(url=None):
    resolver = _resolver.get()
    return resolver is not None and resolver.allows(url)


def assigned_control_enabled(url):
    resolver = _resolver.get()
    return resolver is not None and resolver.prefers_control(url)


def resolve_agent_endpoint(url):
    resolver = _resolver.get()
    if resolver is None or not resolver.allows(url):
        raise RuntimeError("SSH fallback is not configured")
    return resolver.resolve(url)


def invalidate_agent_endpoint(url):
    resolver = _resolver.get()
    if resolver is not None:
        resolver.invalidate(url)


def agent_endpoint_mode(url):
    resolver=_resolver.get()
    return resolver.mode(url) if resolver else "ssh-tunnel"
