"""Cached control metadata is not I/O; new SSH must have an immediate guard."""
from types import SimpleNamespace
import httpx
import pytest
from platform_backend.infrastructure.vps import client, endpoints
from .test_endpoint_resolver_concurrency import relays


@pytest.mark.parametrize('revoked_during_metadata', [False, True])
def test_warm_control_resolution_checks_authority_only_at_payload_boundaries(relays, revoked_during_metadata):
    events=[];revoked=False
    def check():
        events.append('guard')
        if revoked:raise PermissionError('revoked')
    class Control:
        def configured(self,url):return True
        def routes(self,url):
            nonlocal revoked
            events.append('metadata');revoked=revoked_during_metadata
            return [SimpleNamespace(fingerprint='current',credentials={},state_dir='/state',
                target=('agent',80),valid_until=10**12,mode='icmp-control',verify=lambda _:None)]
    resolver=endpoints.AgentEndpointResolver(None,control_lookup=Control(),
        connector=lambda *a:(SimpleNamespace(close=lambda:None),'pin'))
    # Install the warm tunnel before the timed authority scope.
    resolver.resolve('http://10.77.0.7:1111');events.clear();revoked=False
    connection=client.AgentClient('http://10.77.0.7:1111','fixture')
    connection.client.close()
    def respond(request):events.append('http');return httpx.Response(200,json={'status':'ready'})
    connection.client=httpx.Client(transport=httpx.MockTransport(respond))
    try:
        with endpoints.resolver_scope(resolver),client.agent_authority_scope(check):
            if revoked_during_metadata:
                with pytest.raises(PermissionError,match='revoked'):connection.request('GET','/v1/identity')
                assert events==['metadata','guard']
            else:
                assert connection.request('GET','/v1/identity')['status']=='ready'
                assert events==['metadata','guard','http','guard']
    finally:connection.close();resolver.close()


def test_revocation_during_control_metadata_prevents_ssh_credential_use(relays):
    revoked=False;connections=[]
    def check():
        if revoked:raise PermissionError('revoked')
    def connect(*args):connections.append('ssh');return SimpleNamespace(close=lambda:None),'pin'
    class Control:
        def configured(self,url):return True
        def routes(self,url):
            nonlocal revoked
            revoked=True
            def verify(_):client.before_agent_request()
            return [SimpleNamespace(fingerprint='current',credentials={},state_dir='/state',
                target=('agent',80),valid_until=0,mode='icmp-control',verify=verify)]
    resolver=endpoints.AgentEndpointResolver(None,control_lookup=Control(),connector=connect)
    connection=client.AgentClient('http://10.77.0.7:1111','fixture')
    connection.client.close();connection.client=httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail('No revoked payload')))
    try:
        with endpoints.resolver_scope(resolver),client.agent_authority_scope(check):
            with pytest.raises((PermissionError,endpoints.AgentControlUnavailable)):
                connection.request('GET','/v1/identity')
        assert connections==[]
    finally:connection.close();resolver.close()


def test_fallback_credential_lookup_rechecks_before_ssh(relays):
    revoked=False;connections=[]
    def lookup(url):
        nonlocal revoked
        revoked=True
        return {},'/state'
    def check():
        if revoked:raise PermissionError('revoked')
    def connect(*args):connections.append('ssh');return SimpleNamespace(close=lambda:None),'pin'
    resolver=endpoints.AgentEndpointResolver(lookup,enabled=True,connector=connect)
    try:
        with endpoints.resolver_scope(resolver),client.agent_authority_scope(check):
            with pytest.raises(PermissionError,match='revoked'):
                endpoints.resolve_agent_endpoint('http://10.77.0.7:1111')
        assert connections==[]
    finally:resolver.close()


@pytest.mark.parametrize('kind',['adapter','subclass','instance_override'])
def test_unknown_resolver_cannot_inherit_stock_boundary_promise(kind):
    calls=[]
    def resolve(url):calls.append('unknown-network');return 'http://127.0.0.1:49001'
    class Adapter:
        def allows(self,url):return True
        def resolve(self,url):return resolve(url)
    class Override(endpoints.AgentEndpointResolver):
        def resolve(self,url):return resolve(url)
    resolver=Adapter() if kind=='adapter' else Override(None,enabled=True) if kind=='subclass' else endpoints.AgentEndpointResolver(None,enabled=True)
    if kind=='instance_override':resolver.resolve=resolve
    def reject():raise PermissionError('revoked')
    try:
        with endpoints.resolver_scope(resolver),client.agent_authority_scope(reject):
            with pytest.raises(PermissionError,match='revoked'):
                endpoints.resolve_agent_endpoint('http://10.77.0.7:1111')
        assert calls==[]
    finally:
        if hasattr(resolver,'close'):resolver.close()
