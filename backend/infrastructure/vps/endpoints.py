"""Instance-owned SSH relays with injected credential lookup and explicit shutdown."""

from contextlib import contextmanager
from contextvars import ContextVar
import threading
import time
from urllib.parse import urlsplit, urlunsplit
from platform_backend.infrastructure.tunnel import Tunnel
from platform_backend.infrastructure.ssh import connect_ssh
from platform_backend.infrastructure.execution import checkpoint


class AgentControlUnavailable(RuntimeError):
    """No assigned management hop could be verified; no credential disclosure."""


class AgentEndpointResolver:
    def __init__(self, lookup, *, enabled=False, connector=connect_ssh, control_lookup=None):
        self.lookup, self.enabled, self.connector = lookup, enabled, connector
        self.control_lookup=control_lookup
        self._route_meta={}
        self._lock, self._tunnels = threading.RLock(), {}
        self._endpoint_locks = {}
        self._closed = False

    def _ensure_open(self):
        with self._lock:
            if self._closed:
                raise RuntimeError("Agent endpoint resolver is closed")

    def _endpoint_lock(self, key):
        # Never retain the metadata lock while waiting for an endpoint lock or
        # performing credential lookup, SSH connection, or identity verification.
        with self._lock:
            if self._closed:
                raise RuntimeError("Agent endpoint resolver is closed")
            return self._endpoint_locks.setdefault(key, threading.RLock())

    def _connect_tunnel(self, credentials, state_dir, target):
        self._ensure_open()
        from .client import before_agent_request
        before_agent_request()
        self._ensure_open()
        client, _ = self.connector(credentials, state_dir)
        tunnel = None
        try:
            self._ensure_open()
            tunnel = Tunnel(client, target)
            self._ensure_open()
            return tunnel
        except BaseException:
            if tunnel is not None:
                tunnel.close()
            else:
                client.close()
            raise

    def allows(self,url=None):
        return bool(self.enabled or url and self.control_lookup and self.control_lookup.configured(url))

    def prefers_control(self,url):
        # An explicitly assigned management hop must not depend on a successful
        # direct request (or wait for a failed POST) before it can be used.
        return bool(self.control_lookup and self.control_lookup.configured(url))

    def mode(self,url):
        parsed=urlsplit(url)
        return self._route_meta.get((parsed.hostname,parsed.port or 80),{}).get("mode","ssh-tunnel")

    def gateway(self, url):
        parsed = urlsplit(url)
        return self._route_meta.get((parsed.hostname, parsed.port or 80), {}).get('gateway')

    def resolve_control(self,url,key,parsed):
        from .client import (agent_authority_failure_scope,is_agent_authority_failure,
                             agent_execution_checkpoint)
        original=self._tunnels.get(key)
        original_meta=dict(self._route_meta.get(key,{}))
        with agent_authority_failure_scope() as rejected:
            try:
                plans=self.control_lookup.routes(url)
                cached=self._route_meta.get(key,{})
                plans=sorted(plans,key=lambda p:p.fingerprint!=cached.get("fingerprint"))
                for plan in plans[:3]:
                    agent_execution_checkpoint()
                    tunnel=self._tunnels.get(key)
                    fresh=tunnel is None or not tunnel.active() or cached.get("fingerprint")!=plan.fingerprint
                    try:
                        if fresh:
                            if tunnel:tunnel.close()
                            self._tunnels.pop(key,None);self._route_meta.pop(key,None)
                            tunnel=self._connect_tunnel(plan.credentials,plan.state_dir,plan.target)
                            self._tunnels[key]=tunnel
                        endpoint=urlunsplit(("http","127.0.0.1:"+str(tunnel.server.server_address[1]),parsed.path,"",""))
                        if fresh or plan.valid_until<=time.time():plan.verify(endpoint)
                        agent_execution_checkpoint()
                        self._ensure_open()
                        self._route_meta[key]={"fingerprint":plan.fingerprint,"mode":plan.mode,
                                               "gateway":getattr(plan, 'gateway_id', None)}
                        return endpoint
                    except Exception as error:
                        if is_agent_authority_failure(error,rejected):raise
                        if tunnel:tunnel.close()
                        self._tunnels.pop(key,None);self._route_meta.pop(key,None)
                        self._ensure_open()
                raise AgentControlUnavailable("No verified assigned agent control gateway is reachable")
            except BaseException as error:
                caller_failure=is_agent_authority_failure(error,rejected)
                preserve=(caller_failure and original is not None
                    and self._tunnels.get(key) is original and original.active()
                    and 'fingerprint' in original_meta and self._route_meta.get(key)==original_meta)
                if not preserve:
                    try:self._discard(key)
                    except Exception as cleanup_error:raise error from cleanup_error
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
        with self._endpoint_lock(key):
            self._ensure_open()
            if self.control_lookup and self.control_lookup.configured(url):
                return self.resolve_control(url,key,parsed)
            if not self.enabled:raise RuntimeError("SSH fallback is not configured for this agent")
            tunnel = self._tunnels.get(key)
            if tunnel is None or not tunnel.active():
                if tunnel:
                    tunnel.close()
                credentials, state_dir = self.lookup(url)
                tunnel = self._connect_tunnel(credentials, state_dir, key)
                self._tunnels[key] = tunnel
            self._ensure_open()
            return urlunsplit(
                (
                    "http",
                    "127.0.0.1:" + str(tunnel.server.server_address[1]),
                    parsed.path,
                    "",
                    "",
                )
            )

    def _discard(self, key):
        self._route_meta.pop(key, None)
        tunnel = self._tunnels.pop(key, None)
        if tunnel:
            tunnel.close()

    def invalidate(self, url):
        parsed = urlsplit(url)
        key = (parsed.hostname, parsed.port or 80)
        with self._lock:
            lock = self._endpoint_locks.get(key)
        if lock is not None:
            with lock:
                self._discard(key)

    def close(self):
        with self._lock:
            self._closed = True
            locks = tuple(self._endpoint_locks.items())
        # In-flight connects observe _closed and dispose unpublished clients;
        # published tunnels are removed after the endpoint operation releases.
        for key, lock in locks:
            with lock:
                self._discard(key)


_BOUNDARY_GUARDED_RESOLVE = AgentEndpointResolver.resolve
_BOUNDARY_GUARDED_CONNECT = AgentEndpointResolver._connect_tunnel
_BOUNDARY_GUARDED_CONTROL_RESOLVE = AgentEndpointResolver.resolve_control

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
    stock = (type(resolver) is AgentEndpointResolver
        and getattr(resolver.resolve, "__func__", None) is _BOUNDARY_GUARDED_RESOLVE
        and getattr(resolver._connect_tunnel, "__func__", None) is _BOUNDARY_GUARDED_CONNECT
        and getattr(resolver.resolve_control, "__func__", None) is _BOUNDARY_GUARDED_CONTROL_RESOLVE)
    if not stock:
        from .client import before_agent_request
        before_agent_request()
    return resolver.resolve(url)


def invalidate_agent_endpoint(url):
    resolver = _resolver.get()
    if resolver is not None:
        resolver.invalidate(url)


def agent_endpoint_mode(url):
    resolver=_resolver.get()
    return resolver.mode(url) if resolver else "ssh-tunnel"


def agent_endpoint_gateway(url):
    resolver = _resolver.get()
    return resolver.gateway(url) if resolver and hasattr(resolver, 'gateway') else None
