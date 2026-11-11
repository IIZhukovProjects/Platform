import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import insert, select
from platform_backend.modules.vps.repository import Store, hosts
from platform_backend.modules.vps import service as state
from platform_backend.api.vps.agents import install_agent_routes
from platform_vps_worker.agents import run_agent_job
from agent.src.app import create_app as create_agent
from agent.src.modules.identity import TokenState, reset_token_state
from platform_backend.modules.vps.tests.agent_support import store, TOKEN, NEW, ADMIN

@pytest.fixture
def api(store):
    from platform_backend.app import create_app
    with TestClient(client=("127.0.0.1", 50000), app=create_app(store, ADMIN), headers={'Authorization': 'Bearer ' + ADMIN}) as client:
        yield client

@pytest.fixture
def bridge(monkeypatch, tmp_path):
    with TestClient(client=("127.0.0.1", 50000), app=create_agent(tmp_path / 'agent', TOKEN)) as client:

        class Connection:

            def __init__(self, url, token):
                self.token = token

            def request(self, method, path, data=None):
                response = client.request(method, path, json=data, headers={'Authorization': 'Bearer ' + self.token})
                response.raise_for_status()
                return response.json()

            def close(self):
                pass
        monkeypatch.setattr('platform_vps_worker.agents.AgentClient', Connection)
        monkeypatch.setattr('platform_backend.infrastructure.vps.client.AgentClient', Connection)
        yield (client, tmp_path / 'agent')
