import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from platform_backend.api.tests.agent_support import store, TOKEN, ADMIN
from agent.src.modules.configuration import HostConfiguration
from platform_backend.app import create_app
from platform_backend.modules.vps import service as state
from platform_vps_worker import worker
from platform_backend.modules.vps.repository import jobs

@pytest.fixture
def api(store):
    with TestClient(client=("127.0.0.1", 50000), app=create_app(store, ADMIN), headers={'Authorization': 'Bearer ' + ADMIN}) as client:
        yield client

@pytest.fixture
def initial_configuration(store):
    spec = HostConfiguration.model_validate({'hostId': 'vps_one', 'generation': 100, 'network': {'address': '10.77.0.1/24', 'privateKey': base64.b64encode(b'x' * 32).decode(), 'hub': True}, 'dns': {'serve': True, 'records': {'one.vps.platform.internal': '10.77.0.1'}}, 'agent': {'bind': '10.77.0.1', 'token': TOKEN}}).model_dump(mode='json')
    saved = state.persist_spec(store, 'vps_one', spec)
    state.mark_applied(store, 'vps_one', saved['generation'])
    return saved

def revision(api):
    response = api.get('/api/v1/vps/vps_one/configuration')
    assert response.status_code == 200, response.text
    return response.json()['revision']
