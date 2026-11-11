import json
import time
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import insert
from platform_backend.modules.vps.repository import Store, hosts
TOKEN = 'control-token-test-not-a-production-secret'
AGENT_TOKEN = 'agent-token-test-not-a-production-secret'

@pytest.fixture
def store(tmp_path):
    value = Store('sqlite:///' + str(tmp_path / 'control.db'), Fernet.generate_key(), tmp_path)
    with value.engine.begin() as c:
        c.execute(insert(hosts).values(id='vps_one', name='one', mesh_ip='10.77.0.1', status='ready', public=json.dumps({'sshHost': '192.0.2.1', 'sshPort': 22, 'sshUser': 'root', 'agentUrl': 'http://agent'}), credential=value.encrypt({'agent_token': AGENT_TOKEN, 'password': 'private-password'}), observation='{}', updated_at=time.time()))
    yield value
    value.engine.dispose()
