"""A caller's denied job cannot destroy a verified route shared with other jobs."""
from types import SimpleNamespace
import httpx
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import guarded,LeaseLost
from platform_backend.infrastructure.vps import client,endpoints
from .test_endpoint_resolver_concurrency import relays

URL='http://10.77.0.7:1111'
KEY=('10.77.0.7',1111)


class Control:
    def __init__(self):self.routes_count=0;self.verifications=[];self.verify_error=None;self.after_verify=None;self.valid_until=0;self.prefix=''
    def configured(self,url):return True
    def routes(self,url):
        self.routes_count+=1
        def verify(endpoint):
            self.verifications.append(endpoint);client.before_agent_request()
            if self.verify_error:raise self.verify_error
            if self.after_verify:self.after_verify()
        return [SimpleNamespace(fingerprint=self.prefix+name,credentials={},state_dir='/state',target=('agent',80),
            valid_until=self.valid_until,mode='icmp-control',verify=verify) for name in ('primary','alternative')]


def system():
    control=Control();connections=[];payloads=[]
    def connect(*args):connections.append('ssh');return SimpleNamespace(close=lambda:None),'pin'
    resolver=endpoints.AgentEndpointResolver(None,control_lookup=control,connector=connect)
    connection=client.AgentClient(URL,'fixture');connection.client.close()
    connection.client=httpx.Client(transport=httpx.MockTransport(lambda req:(payloads.append(req.method) or httpx.Response(200,json={'status':'ready'}))))
    return control,connections,payloads,resolver,connection


def failures():return [PermissionError('revoked caller'),DomainError('forbidden','Revoked caller'),httpx.ConnectError('Cannot check caller'),LeaseLost('Lost caller')]


@pytest.mark.parametrize('error',failures(),ids=['permission','scope','transport-shaped','lease'])
def test_caller_denial_keeps_verified_tunnel_and_next_caller_rechecks(relays,error):
    control,connections,payloads,resolver,connection=system()
    try:
        resolver.resolve(URL);original=relays[0];before=control.routes_count
        def deny():raise error
        with endpoints.resolver_scope(resolver),client.agent_authority_scope(deny):
            with pytest.raises(type(error)) as raised:connection.request('GET','/v1/identity')
        assert raised.value is error
        assert control.routes_count==before+1 and connections==['ssh']
        assert not original.closed and resolver._tunnels[KEY] is original
        assert payloads==[]
        checks=[]
        with endpoints.resolver_scope(resolver),client.agent_authority_scope(lambda:checks.append('current')):
            assert connection.request('GET','/v1/identity')['status']=='ready'
        assert len(checks)==3 # Identity verification, actual payload, response.
        assert resolver._tunnels[KEY] is original and connections==['ssh'] and payloads==['GET']
        assert len(control.verifications)==3 # Warm, denied, next authorized caller.
    finally:connection.close();resolver.close()


def test_denial_after_new_ssh_connect_disposes_unverified_tunnel_without_fallback(relays):
    control,connections,payloads,resolver,connection=system();checks=[];error=PermissionError('Revoked during connect')
    def authorize():
        checks.append('guard')
        if len(checks)>1:raise error
    try:
        with endpoints.resolver_scope(resolver),client.agent_authority_scope(authorize):
            with pytest.raises(PermissionError) as raised:connection.request('POST','/v1/data/tasks',{})
        assert raised.value is error and connections==['ssh'] and len(relays)==1
        assert relays[0].closed and not resolver._tunnels and payloads==[]
    finally:connection.close();resolver.close()


def test_execution_cancellation_after_verification_preserves_verified_tunnel(relays):
    control,connections,_,resolver,connection=system();cancelled=False
    class Guard:
        def check(self,connection=None):
            if cancelled:raise LeaseLost('Cancelled caller')
    def cancel():
        nonlocal cancelled
        cancelled=True
    try:
        resolver.resolve(URL);original=relays[0];control.after_verify=cancel
        with guarded(Guard()):
            with pytest.raises(LeaseLost):resolver.resolve(URL)
        assert not original.closed and resolver._tunnels[KEY] is original
        assert connections==['ssh']
    finally:connection.close();resolver.close()


@pytest.mark.parametrize('error',[PermissionError('Wrong identity'),httpx.ConnectError('Unreachable route')],ids=['permission-shaped','network'])
def test_real_verification_failure_still_invalidates_shared_tunnel(relays,error):
    control,connections,_,resolver,connection=system()
    try:
        resolver.resolve(URL);original=relays[0];control.verify_error=error
        with pytest.raises(endpoints.AgentControlUnavailable):resolver.resolve(URL)
        assert original.closed and not resolver._tunnels
        assert connections==['ssh','ssh']
    finally:connection.close();resolver.close()


def test_reusing_exception_object_outside_guard_is_not_a_caller_denial(relays):
    control,_,_,resolver,connection=system();error=PermissionError('Same error instance')
    def deny():raise error
    try:
        resolver.resolve(URL)
        with client.agent_authority_scope(deny):
            with pytest.raises(PermissionError):resolver.resolve(URL)
        control.verify_error=error
        with pytest.raises(endpoints.AgentControlUnavailable):resolver.resolve(URL)
        assert not resolver._tunnels and all(t.closed for t in relays)
    finally:connection.close();resolver.close()


@pytest.mark.parametrize('method',['GET','POST'])
def test_transport_shaped_denial_at_payload_boundary_cannot_trigger_retry(relays,method):
    control,connections,payloads,resolver,connection=system();error=httpx.ConnectTimeout('Caller unavailable')
    def deny():raise error
    try:
        resolver.resolve(URL);original=relays[0];control.valid_until=10**12;before=control.routes_count
        with endpoints.resolver_scope(resolver),client.agent_authority_scope(deny):
            with pytest.raises(httpx.ConnectTimeout) as raised:connection.request(method,'/v1/data/tasks',{})
        assert raised.value is error and control.routes_count==before+1
        assert not original.closed and resolver._tunnels[KEY] is original
        assert connections==['ssh'] and payloads==[]
    finally:connection.close();resolver.close()


def test_metadata_route_revocation_still_discards_cached_transport(relays):
    control,_,_,resolver,connection=system()
    def withdrawn(url):raise PermissionError('Route withdrawn')
    try:
        resolver.resolve(URL);original=relays[0];control.routes=withdrawn
        with pytest.raises(PermissionError):resolver.resolve(URL)
        assert original.closed and not resolver._tunnels
    finally:connection.close();resolver.close()


def test_changed_route_cannot_keep_stale_verified_transport_on_denial(relays):
    control,connections,payloads,resolver,connection=system()
    def deny():raise PermissionError('Caller revoked')
    try:
        resolver.resolve(URL);original=relays[0];control.prefix='changed-'
        with client.agent_authority_scope(deny):
            with pytest.raises(PermissionError):resolver.resolve(URL)
        assert original.closed and not resolver._tunnels
        assert connections==['ssh'] and payloads==[]
    finally:connection.close();resolver.close()


def test_failure_capture_restores_nested_scopes_and_does_not_cross_threads():
    from concurrent.futures import ThreadPoolExecutor
    error=PermissionError('Outer caller');other=PermissionError('Thread caller')
    def reject(value):raise value
    with client.agent_authority_failure_scope() as outer:
        with client.agent_authority_failure_scope() as inner:
            with client.agent_authority_scope(lambda:reject(error)):
                with pytest.raises(PermissionError):client.before_agent_request()
        assert client.is_agent_authority_failure(error,outer) and client.is_agent_authority_failure(error,inner)
        def elsewhere():
            with client.agent_authority_scope(lambda:reject(other)):
                with pytest.raises(PermissionError):client.before_agent_request()
        with ThreadPoolExecutor(max_workers=1) as pool:pool.submit(elsewhere).result(2)
        assert not client.is_agent_authority_failure(other,outer)
        with client.agent_authority_failure_scope() as another:
            assert not client.is_agent_authority_failure(error,another)
    with client.agent_authority_failure_scope() as fresh:assert not fresh
