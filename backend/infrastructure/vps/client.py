"""Private agent HTTP; optional, observable SSH TCP relay when VPN cannot connect."""

import httpx
from platform_backend.infrastructure.http import create_http_client
from .endpoints import (
    fallback_enabled,
    assigned_control_enabled,
    resolve_agent_endpoint,
    invalidate_agent_endpoint,
    agent_endpoint_mode,
    agent_endpoint_gateway,
)


from platform_backend.infrastructure.execution import checkpoint


_BOUNDARY_GUARDED_ENDPOINT_RESOLUTION = resolve_agent_endpoint

def _resolve_endpoint(url):
    # The stock resolver guards actual SSH connects. Injected resolvers retain
    # the conservative outer guard before executing their unknown code.
    if resolve_agent_endpoint is not _BOUNDARY_GUARDED_ENDPOINT_RESOLUTION:
        before_agent_request()
    return resolve_agent_endpoint(url)


from contextvars import ContextVar
from contextlib import contextmanager

_authority=ContextVar("agent_request_authority",default=None)


@contextmanager
def agent_authority_scope(check, *, check_response=True):
    previous=_authority.get()
    def combined(*,response=False):
        if previous:previous(response=response)
        if check_response or not response:check()
    token=_authority.set(combined)
    try:yield
    finally:_authority.reset(token)


_authority_failures=ContextVar("agent_authority_failure_scopes",default=())


@contextmanager
def agent_authority_failure_scope():
    """Classify this caller's failures without marking shared exceptions/routes."""
    failures=[]
    token=_authority_failures.set((*_authority_failures.get(),failures))
    try:yield failures
    finally:_authority_failures.reset(token)


def _record_authority_failure(error):
    for failures in _authority_failures.get():failures.append(error)


def is_agent_authority_failure(error,failures):
    return any(prior is error for prior in failures)


def agent_execution_checkpoint():
    # Metadata checkpoints check only the execution lease, not full authority.
    try:checkpoint()
    except BaseException as error:
        _record_authority_failure(error)
        raise


def _agent_request_check(*,response=False):
    try:
        checkpoint()
        if check:=_authority.get():check(response=response)
    except BaseException as error:
        _record_authority_failure(error)
        raise


def before_agent_request():
    _agent_request_check()


def after_agent_response():
    # Pass the phase only to this check invocation. An outer guard may itself
    # perform I/O; that nested boundary must still run all pre-request checks.
    _agent_request_check(response=True)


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
        with agent_authority_failure_scope() as rejected:
            def send():
                try:
                    if self.transport!="wireguard" or assigned_control_enabled(self.url):
                        # Cached metadata lookup performs no remote I/O. The
                        # resolver guards SSH creation at its actual boundary.
                        self.endpoint=_resolve_endpoint(self.url)
                        self.transport=agent_endpoint_mode(self.url)
                    before_agent_request()
                    return self.client.request(method, self.endpoint + path, json=data)
                except (httpx.ConnectTimeout, httpx.ConnectError) as error:
                    if is_agent_authority_failure(error,rejected) or not fallback_enabled(self.url) or self.transport != "wireguard":
                        raise
                    self.endpoint = _resolve_endpoint(self.url)
                    self.transport = agent_endpoint_mode(self.url)
                    before_agent_request()
                    return self.client.request(method, self.endpoint + path, json=data)

            try:
                response = send()
            except (httpx.TransportError,) as error:
                if is_agent_authority_failure(error,rejected):raise
                if method.upper() not in ("GET", "HEAD"):
                    raise
                if self.transport != "wireguard":
                    invalidate_agent_endpoint(self.url)
                    self.endpoint = _resolve_endpoint(self.url)
                    self.transport=agent_endpoint_mode(self.url)
                before_agent_request()
                response = self.client.request(method, self.endpoint + path, json=data)
            after_agent_response()
            if response.status_code >= 400:
                raise AgentHTTPError(response.status_code)
            result = response.json()
            if isinstance(result, dict):
                result["_transport"] = {
                    "mode": self.transport,
                    "degraded": self.transport != "wireguard",
                }
                if gateway := agent_endpoint_gateway(self.url):
                    result['_transport']['gatewayVpsId'] = gateway
            return result

    def close(self):
        self.client.close()


# Keep the exact implementation, so an overridden/monkeypatched adapter cannot
# accidentally inherit a promise that it performs the boundary guards itself.
_BOUNDARY_GUARDED_REQUEST = AgentClient.request


def checked_agent_request(client, check, method, path, body=None, *, check_response=True):
    """Guard real I/O and responses, including injected/overridden adapters.

    Only immutable inspections finalized by a full atomic typed ACK may set
    check_response=False for this one hook. Outer access guards and the lease
    checkpoint always run after the response. Never use it for private payloads
    or return a positive result without its complete ACK authorization.
    """
    stock = getattr(client.request, "__func__", None) is _BOUNDARY_GUARDED_REQUEST
    with agent_authority_scope(check,check_response=check_response):
        if not stock:
            before_agent_request()
        result = client.request(method, path, body) if body is not None else client.request(method, path)
        if not stock:
            after_agent_response()
        return result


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
