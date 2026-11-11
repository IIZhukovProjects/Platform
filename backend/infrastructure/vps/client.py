"""Private agent HTTP; optional, observable SSH TCP relay when VPN cannot connect."""

import httpx
from platform_backend.infrastructure.http import create_http_client
from .endpoints import (
    fallback_enabled,
    resolve_agent_endpoint,
    invalidate_agent_endpoint,
)


from platform_backend.infrastructure.execution import checkpoint


class AgentHTTPError(RuntimeError):
    def __init__(self, status_code):
        self.status_code = status_code
        super().__init__("Agent returned HTTP " + str(status_code))


class AgentClient:
    def __init__(self, url, token):
        self.url = url.rstrip("/")
        self.endpoint = self.url
        self.transport = "wireguard"
        self.client = create_http_client(headers={"Authorization": "Bearer " + token})

    def request(self, method, path, data=None):
        checkpoint()

        def send():
            checkpoint()
            try:
                return self.client.request(method, self.endpoint + path, json=data)
            except (httpx.ConnectTimeout, httpx.ConnectError):
                if not fallback_enabled() or self.transport != "wireguard":
                    raise
                self.endpoint = resolve_agent_endpoint(self.url)
                self.transport = "ssh-tunnel"
                return self.client.request(method, self.endpoint + path, json=data)

        try:
            response = send()
        except (httpx.TransportError,):
            if method.upper() not in ("GET", "HEAD"):
                raise
            checkpoint()
            if self.transport == "ssh-tunnel":
                invalidate_agent_endpoint(self.url)
                self.endpoint = resolve_agent_endpoint(self.url)
            response = self.client.request(method, self.endpoint + path, json=data)
        checkpoint()
        if response.status_code >= 400:
            raise AgentHTTPError(response.status_code)
        result = response.json()
        if isinstance(result, dict):
            result["_transport"] = {
                "mode": self.transport,
                "degraded": self.transport != "wireguard",
            }
        return result

    def close(self):
        self.client.close()


# Request-scoped adapter injection keeps simulated transports out of production state.
from contextlib import contextmanager
from contextvars import ContextVar

_connection_factory = ContextVar("agent_connection_factory", default=None)


@contextmanager
def agent_connection_scope(factory):
    token = _connection_factory.set(factory)
    try:
        yield
    finally:
        _connection_factory.reset(token)


def agent_connection(url, token):
    factory = _connection_factory.get() or AgentClient
    return factory(url, token)
