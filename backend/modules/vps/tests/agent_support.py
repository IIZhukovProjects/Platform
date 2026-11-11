from platform_backend.modules.vps import service as state
import json
import time
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import insert
from platform_backend.modules.vps.repository import Store, hosts
TOKEN = 'agent-test-token-long-enough-for-controller'
NEW = 'new-agent-test-token-long-enough-for-rotation'
ADMIN = 'controller-admin-test-token'

@pytest.fixture
def store(tmp_path):
    store = Store('sqlite:///' + str(tmp_path / 'control.sqlite3'), Fernet.generate_key(), tmp_path)
    state.initialize(store)
    with store.engine.begin() as c:
        c.execute(insert(hosts).values(id='vps_one', name='one', mesh_ip='10.77.0.1', status='ready', public=json.dumps({'sshHost': '192.0.2.1', 'sshPort': 22, 'sshUser': 'root', 'agentUrl': 'http://agent'}), credential=store.encrypt({'agent_token': TOKEN, 'password': 'never-show-this-password'}), observation='{}', updated_at=time.time()))
    yield store
    store.engine.dispose()
