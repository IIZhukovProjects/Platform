import httpx
import pytest
from platform_backend.infrastructure.vps import client


def test_assigned_control_precedes_first_mutation_and_never_replays_its_timeout(monkeypatch):
    events = []
    monkeypatch.setattr(client, 'assigned_control_enabled', lambda _: True)
    monkeypatch.setattr(client, 'agent_endpoint_mode', lambda _: 'icmp-control')

    def resolve(url):
        events.append('resolve')
        return 'http://127.0.0.1:49001'

    def respond(request):
        events.append('post')
        assert str(request.url) == 'http://127.0.0.1:49001/v1/commands'
        assert request.headers['Authorization'] == 'Bearer fixture-token'
        assert request.read() == b'{"commandId":"immutable-command"}'
        raise httpx.ReadTimeout('Accepted but receipt lost', request=request)

    monkeypatch.setattr(client, 'resolve_agent_endpoint', resolve)
    monkeypatch.setattr(client, 'invalidate_agent_endpoint', lambda _: pytest.fail('Do not replay POST'))
    connection = client.AgentClient('http://10.77.0.7:1111', 'fixture-token')
    connection.client.close()
    connection.client = httpx.Client(transport=httpx.MockTransport(respond), headers={'Authorization': 'Bearer fixture-token'})
    try:
        with pytest.raises(httpx.ReadTimeout):
            connection.request('POST', '/v1/commands', {'commandId': 'immutable-command'})
        assert events == ['resolve', 'post']
    finally:
        connection.close()


def test_revocation_during_assigned_control_resolution_blocks_first_payload(monkeypatch):
    revoked = False
    monkeypatch.setattr(client, 'assigned_control_enabled', lambda _: True)

    def resolve(url):
        nonlocal revoked
        revoked = True
        return 'http://127.0.0.1:49001'

    def authority():
        if revoked:
            raise PermissionError('revoked')

    monkeypatch.setattr(client, 'resolve_agent_endpoint', resolve)
    connection = client.AgentClient('http://10.77.0.7:1111', 'fixture-token')
    connection.client.close()
    connection.client = httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail('No payload after revocation')))
    try:
        with client.agent_authority_scope(authority):
            with pytest.raises(PermissionError, match='revoked'):
                connection.request('POST', '/v1/commands', {'commandId': 'immutable-command'})
    finally:
        connection.close()

def test_connect_failure_uses_enrolled_tcp_relay_and_marks_degraded(monkeypatch):
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectTimeout('VPN unavailable', request=request)
        return httpx.Response(202, json={'status': 'queued'})
    monkeypatch.setattr(client, 'fallback_enabled', lambda *args: True)
    monkeypatch.setattr(client, 'resolve_agent_endpoint', lambda url: 'http://127.0.0.1:49001')
    connection = client.AgentClient('http://10.77.0.1:1111', 'private-test-token')
    connection.client.close()
    connection.client = httpx.Client(transport=httpx.MockTransport(respond), headers={'Authorization': 'Bearer private-test-token'})
    try:
        value = connection.request('POST', '/v1/commands', {'commandId': 'one', 'argv': ['true']})
        assert value['_transport'] == {'mode': 'ssh-tunnel', 'degraded': True}
        assert str(calls[1].url) == 'http://127.0.0.1:49001/v1/commands'
        assert calls[0].content == calls[1].content
        assert calls[1].headers['authorization'] == 'Bearer private-test-token'
    finally:
        connection.close()

def test_ambiguous_read_timeout_is_never_replayed(monkeypatch):

    def respond(request):
        raise httpx.ReadTimeout('Response lost', request=request)
    monkeypatch.setattr(client, 'fallback_enabled', lambda *args: True)

    def forbidden(url):
        raise AssertionError('A possibly delivered command must not be replayed')
    monkeypatch.setattr(client, 'resolve_agent_endpoint', forbidden)
    connection = client.AgentClient('http://10.77.0.1:1111', 'token')
    connection.client.close()
    connection.client = httpx.Client(transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(httpx.ReadTimeout):
            connection.request('POST', '/v1/commands', {'commandId': 'one'})
    finally:
        connection.close()

def test_auth_rejection_never_bypasses_revocation_with_ssh(monkeypatch):
    monkeypatch.setattr(client, 'fallback_enabled', lambda *args: True)
    monkeypatch.setattr(client, 'resolve_agent_endpoint', lambda url: pytest.fail('401 must not trigger fallback'))
    connection = client.AgentClient('http://10.77.0.1:1111', 'revoked-token')
    connection.client.close()
    connection.client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(401, json={'detail': 'revoked'})))
    try:
        with pytest.raises(RuntimeError, match='401'):
            connection.request('GET', '/v1/system')
    finally:
        connection.close()

def test_read_only_polling_reconnects_stale_relay_once(monkeypatch):
    calls, invalidated = ([], [])

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError('private network unavailable', request=request)
        if len(calls) == 2:
            raise httpx.RemoteProtocolError('stale SSH channel', request=request)
        return httpx.Response(200, json={'status': 'ready'})
    monkeypatch.setattr(client, 'fallback_enabled', lambda *args: True)
    monkeypatch.setattr(client, 'resolve_agent_endpoint', lambda url: 'http://127.0.0.1:49001')
    monkeypatch.setattr(client, 'invalidate_agent_endpoint', invalidated.append)
    connection = client.AgentClient('http://10.77.0.1:1111', 'token')
    connection.client.close()
    connection.client = httpx.Client(transport=httpx.MockTransport(respond))
    try:
        assert connection.request('GET', '/v1/identity')['status'] == 'ready'
        assert len(calls) == 3 and invalidated == ['http://10.77.0.1:1111']
    finally:
        connection.close()

def test_ambiguous_mutation_on_relay_is_not_replayed(monkeypatch):
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError('VPN unavailable', request=request)
        raise httpx.ReadTimeout('lost receipt', request=request)
    monkeypatch.setattr(client, 'fallback_enabled', lambda *args: True)
    monkeypatch.setattr(client, 'resolve_agent_endpoint', lambda url: 'http://127.0.0.1:49001')
    monkeypatch.setattr(client, 'invalidate_agent_endpoint', lambda url: pytest.fail('No blind POST retry'))
    connection = client.AgentClient('http://10.77.0.1:1111', 'token')
    connection.client.close()
    connection.client = httpx.Client(transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(httpx.ReadTimeout):
            connection.request('POST', '/v1/commands', {'commandId': 'one'})
        assert len(calls) == 2
    finally:
        connection.close()


@pytest.mark.parametrize("failure", [httpx.RemoteProtocolError, httpx.ReadTimeout])
@pytest.mark.parametrize("failed_attempts", [1, 2])
def test_direct_read_retries_transient_failure_at_most_once(monkeypatch, failure, failed_attempts):
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) <= failed_attempts:
            raise failure("interrupted read", request=request)
        return httpx.Response(200, json={"status": "running"})

    monkeypatch.setattr(client, "fallback_enabled", lambda *args: False)
    monkeypatch.setattr(client, "resolve_agent_endpoint", lambda _: pytest.fail("No transport change"))
    connection = client.AgentClient("http://10.77.0.1:1111", "fixture-token")
    connection.client.close()
    connection.client = httpx.Client(transport=httpx.MockTransport(respond), headers={"Authorization": "Bearer fixture-token"})
    try:
        if failed_attempts == 2:
            with pytest.raises(failure):
                connection.request("GET", "/v1/data/tasks/fixture")
        else:
            assert connection.request("GET", "/v1/data/tasks/fixture")["status"] == "running"
        assert len(calls) == 2
        assert all(request.headers["Authorization"] == "Bearer fixture-token" for request in calls)
        assert all(str(request.url) == "http://10.77.0.1:1111/v1/data/tasks/fixture" for request in calls)
    finally:
        connection.close()


def test_backend_package_requires_its_bundled_agent_version():
    import tomllib
    from pathlib import Path
    root=Path(__file__).resolve().parents[3]
    agent=tomllib.loads((root/'agent/pyproject.toml').read_text())['project']['version']
    dependencies=tomllib.loads((root/'backend/pyproject.toml').read_text())['project']['dependencies']
    assert 'platform-vps-agent=='+agent in dependencies


@pytest.mark.parametrize("revoke_after_response", [False, True])
def test_direct_request_guards_each_network_boundary_without_duplicate_db_checks(monkeypatch, revoke_after_response):
    # A full scoped guard reads current DB authority. Duplicate checks before
    # the same network boundary can consume a short health probe's whole TTL.
    events=[];revoked=False
    def authority():
        events.append("guard")
        if revoked:raise PermissionError("revoked")
    def respond(request):
        nonlocal revoked
        events.append("http")
        revoked=revoke_after_response
        return httpx.Response(200,json={"status":"ready"})
    connection=client.AgentClient("http://10.77.0.1:1111","fixture-token")
    connection.client.close()
    connection.client=httpx.Client(transport=httpx.MockTransport(respond))
    try:
        with client.agent_authority_scope(authority):
            if revoke_after_response:
                with pytest.raises(PermissionError,match="revoked"):connection.request("GET","/v1/identity")
            else:assert connection.request("GET","/v1/identity")["status"]=="ready"
        assert events==["guard","http","guard"]
    finally:connection.close()


def test_revocation_during_fallback_resolution_prevents_second_network_attempt(monkeypatch):
    calls=[];revoked=False
    def authority():
        if revoked:raise PermissionError("revoked")
    def respond(request):
        calls.append(request)
        raise httpx.ConnectError("unavailable",request=request)
    def resolve(url):
        nonlocal revoked
        revoked=True
        return "http://127.0.0.1:49001"
    monkeypatch.setattr(client,"fallback_enabled",lambda _:True)
    monkeypatch.setattr(client,"resolve_agent_endpoint",resolve)
    connection=client.AgentClient("http://10.77.0.1:1111","fixture-token")
    connection.client.close();connection.client=httpx.Client(transport=httpx.MockTransport(respond))
    try:
        with client.agent_authority_scope(authority):
            with pytest.raises(PermissionError,match="revoked"):connection.request("POST","/v1/commands",{})
        assert len(calls)==1
    finally:connection.close()


@pytest.mark.parametrize('kind',['stock','adapter','override'])
@pytest.mark.parametrize('revoke_after_response',[False,True])
def test_typed_request_has_one_scoped_check_before_and_after_for_each_client_kind(kind,revoke_after_response):
    events=[];revoked=False
    def check():
        events.append('guard')
        if revoked:raise PermissionError('revoked')
    def response():
        nonlocal revoked
        events.append('http');revoked=revoke_after_response
        return {'status':'ready'}
    class Adapter:
        def request(self,method,path,body=None):return response()
        def close(self):pass
    class Override(client.AgentClient):
        def request(self,method,path,body=None):return response()
    connection=Adapter() if kind=='adapter' else Override('http://10.77.0.1:1111','fixture') if kind=='override' else client.AgentClient('http://10.77.0.1:1111','fixture')
    if kind=='stock':
        connection.client.close();connection.client=httpx.Client(transport=httpx.MockTransport(lambda request:httpx.Response(200,json=response())))
    try:
        if revoke_after_response:
            with pytest.raises(PermissionError,match='revoked'):client.checked_agent_request(connection,check,'GET','/v1/identity')
        else:assert client.checked_agent_request(connection,check,'GET','/v1/identity')['status']=='ready'
        assert events==['guard','http','guard']
    finally:connection.close()
