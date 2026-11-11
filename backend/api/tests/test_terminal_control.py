from platform_backend.modules.vps import service as terminal_service
"""Real controller protocol tests with an in-memory asynchronous upstream transport."""
import asyncio
import hashlib
import hmac
import json
import time
import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from platform_backend.api.tests.support import store, TOKEN, AGENT_TOKEN
from platform_backend.api.vps import terminal

@pytest.fixture
def api(store):
    app = FastAPI()

    def auth(authorization: str | None=Header(default=None)):
        if not authorization or not hmac.compare_digest(authorization, 'Bearer ' + TOKEN):
            raise HTTPException(401)
    from fastapi.exception_handlers import http_exception_handler
    from platform_backend.api.common.errors import install_domain_errors
    app.add_exception_handler(HTTPException, http_exception_handler)
    terminal.install_terminal_routes(app, store, auth)
    install_domain_errors(app)
    with TestClient(client=("127.0.0.1", 50000), app=app, headers={'Authorization': 'Bearer ' + TOKEN}) as client:
        yield client

def create(api):
    response = api.post('/api/v1/terminal-sessions', json={'vpsId': 'vps_one', 'columns': 100, 'rows': 40})
    assert response.status_code == 201, response.text
    return response

@pytest.fixture
def upstream(monkeypatch):
    instances = []

    class Upstream:

        def __init__(self):
            self.queue = asyncio.Queue()
            self.messages = []
            self.closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            self.closed = True

        async def send(self, data):
            message = json.loads(data)
            self.messages.append(message)
            if message['type'] == 'input':
                await self.queue.put(json.dumps({'type': 'output', 'data': 'echo:' + message['data']}))

        def __aiter__(self):
            return self

        async def __anext__(self):
            return await self.queue.get()

    def connect(uri, token):
        assert uri == 'ws://agent/v1/terminal'
        assert token == AGENT_TOKEN
        value = Upstream()
        instances.append(value)
        return value
    monkeypatch.setattr(terminal, 'upstream_connect', connect)
    return instances

def test_create_needs_auth_and_ready_host(api, store):
    assert api.post('/api/v1/terminal-sessions', json={'vpsId': 'vps_one'}, headers={'Authorization': 'wrong'}).status_code == 401
    assert api.post('/api/v1/terminal-sessions', json={'vpsId': 'missing'}).status_code == 404
    store.save_host('vps_one', status='preparing')
    assert api.post('/api/v1/terminal-sessions', json={'vpsId': 'vps_one'}).status_code == 409

def test_connect_token_is_hashed_and_never_read_back(api, store):
    response = create(api)
    value = response.json()
    identity = value['data']['id']
    token = value['connectToken']
    assert response.headers['cache-control'] == 'no-store'
    raw, record = terminal_service.read_terminal(store, identity)
    assert token not in raw
    assert record['tokenHash'] == hashlib.sha256(token.encode()).hexdigest()
    metadata = api.get('/api/v1/terminal-sessions/' + identity)
    assert token not in metadata.text and 'tokenHash' not in metadata.text
    assert metadata.json()['entities']['terminalSessions'][identity]['recordingEnabled'] is False
    assert api.post('/api/v1/terminal-sessions', json={'vpsId': 'vps_one', 'columns': 999}).status_code == 422

@pytest.mark.parametrize('origin', [None, 'https://attacker.example'])
def test_origin_rejected_before_auth(api, origin):
    value = create(api).json()
    headers = {'Origin': origin} if origin else {}
    with pytest.raises(WebSocketDisconnect):
        with api.websocket_connect('/api/v1/terminal-sessions/' + value['data']['id'] + '/stream', headers=headers):
            pass

def test_terminal_forwards_input_resize_and_output_closes_upstream(api, store, upstream):
    value = create(api).json()
    identity = value['data']['id']
    with api.websocket_connect('/api/v1/terminal-sessions/' + identity + '/stream', headers={'Origin': 'http://localhost:8000'}) as socket:
        socket.send_json({'type': 'authenticate', 'token': value['connectToken']})
        assert socket.receive_json() == {'type': 'ready', 'sessionId': identity}
        socket.send_json({'type': 'resize', 'columns': 110, 'rows': 30})
        socket.send_json({'type': 'input', 'data': 'whoami\n'})
        assert socket.receive_json() == {'type': 'output', 'data': 'echo:whoami\n'}
    assert upstream[0].closed
    assert upstream[0].messages[0] == {'type': 'resize', 'columns': 100, 'rows': 40}
    _, session = terminal_service.read_terminal(store, identity)
    assert session['status'] == 'closed' and session['tokenHash'] == ''
    assert 'whoami' not in json.dumps(session)
    with pytest.raises(WebSocketDisconnect):
        with api.websocket_connect('/api/v1/terminal-sessions/' + identity + '/stream', headers={'Origin': 'http://localhost:8000'}) as socket:
            socket.send_json({'type': 'authenticate', 'token': value['connectToken']})
            socket.receive_json()
    assert len(upstream) == 1

def test_grant_is_consumed_once_across_simultaneous_connections(api, upstream):
    value = create(api).json()
    path = '/api/v1/terminal-sessions/' + value['data']['id'] + '/stream'
    with api.websocket_connect(path, headers={'Origin': 'http://localhost:8000'}) as first:
        first.send_json({'type': 'authenticate', 'token': value['connectToken']})
        assert first.receive_json()['type'] == 'ready'
        with pytest.raises(WebSocketDisconnect):
            with api.websocket_connect(path, headers={'Origin': 'http://localhost:8000'}) as second:
                second.send_json({'type': 'authenticate', 'token': value['connectToken']})
                second.receive_json()
        assert len(upstream) == 1

@pytest.mark.parametrize('case', ['wrong-token', 'expired', 'revoked'])
def test_invalid_grants_never_open_upstream(api, store, upstream, case):
    value = create(api).json()
    identity = value['data']['id']
    token = value['connectToken']
    if case == 'wrong-token':
        token = 'wrong'
    if case == 'expired':
        raw, record = terminal_service.read_terminal(store, identity)
        record['connectUntil'] = time.time() - 1
        assert terminal_service.replace_terminal(store, identity, raw, record)
    if case == 'revoked':
        assert api.delete('/api/v1/terminal-sessions/' + identity).status_code == 204
    with pytest.raises(WebSocketDisconnect):
        with api.websocket_connect('/api/v1/terminal-sessions/' + identity + '/stream', headers={'Origin': 'http://localhost:8000'}) as socket:
            socket.send_json({'type': 'authenticate', 'token': token})
            socket.receive_json()
    assert upstream == []

def test_revocation_closes_active_connection_and_upstream(api, store, upstream):
    value = create(api).json()
    identity = value['data']['id']
    with api.websocket_connect('/api/v1/terminal-sessions/' + identity + '/stream', headers={'Origin': 'http://localhost:8000'}) as socket:
        socket.send_json({'type': 'authenticate', 'token': value['connectToken']})
        assert socket.receive_json()['type'] == 'ready'
        assert api.delete('/api/v1/terminal-sessions/' + identity).status_code == 204
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()
    assert upstream[0].closed
    assert terminal_service.read_terminal(store, identity)[1]['status'] == 'revoked'

def test_oversized_input_closes_bridge(api, upstream):
    value = create(api).json()
    identity = value['data']['id']
    with api.websocket_connect('/api/v1/terminal-sessions/' + identity + '/stream', headers={'Origin': 'http://localhost:8000'}) as socket:
        socket.send_json({'type': 'authenticate', 'token': value['connectToken']})
        assert socket.receive_json()['type'] == 'ready'
        socket.send_json({'type': 'input', 'data': 'x' * 9000})
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()
    assert upstream[0].closed
    assert all((message['type'] != 'input' for message in upstream[0].messages))
