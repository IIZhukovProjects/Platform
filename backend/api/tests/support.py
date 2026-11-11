import pytest
from fastapi.testclient import TestClient
from platform_backend.app import create_app
from platform_vps_worker import worker
from agent.src.app import create_app as create_agent
from platform_backend.modules.vps.tests.support import store, TOKEN, AGENT_TOKEN

@pytest.fixture
def api(store):
    with TestClient(client=("127.0.0.1", 50000), app=create_app(store, TOKEN), headers={'Authorization': 'Bearer ' + TOKEN}) as client:
        yield client

@pytest.fixture
def bridge(monkeypatch, tmp_path):
    with TestClient(client=("127.0.0.1", 50000), app=create_agent(tmp_path / 'agent', AGENT_TOKEN), headers={'Authorization': 'Bearer ' + AGENT_TOKEN}) as client:

        class LocalAgentClient:

            def __init__(self, url, token):
                assert url == 'http://agent' and token == AGENT_TOKEN

            def request(self, method, path, data=None):
                response = client.request(method, path, json=data)
                response.raise_for_status()
                return response.json()

            def close(self):
                pass
        monkeypatch.setattr(worker, 'AgentClient', LocalAgentClient)
        monkeypatch.setattr('platform_backend.infrastructure.vps.client.AgentClient', LocalAgentClient)
        yield client
