"""Stopping an already-owned project is used by VPS detach; deployment is absent."""
import sys
import pytest
from fastapi.testclient import TestClient
from agent.src.app import create_app
from agent.src.infrastructure import process
from agent.src.infrastructure.storage import Receipts
from agent.src.tasks import stop_application
from .support import TOKEN, HEADERS, wait

@pytest.mark.parametrize('exit_code, expected', [(0, 'succeeded'), (5, 'failed')])
def test_down_removes_routes_only_after_confirmed_success(tmp_path, monkeypatch, exit_code, expected):
    monkeypatch.setenv('PLATFORM_AGENT_PRIVATE_IP', '10.77.0.3')
    monkeypatch.setenv('PLATFORM_AGENT_INGRESS_CONFIG', str(tmp_path/'nginx.conf'))
    manifest = tmp_path/'owned.yaml'
    manifest.write_text('services: {}')
    receipts = Receipts(tmp_path)
    with receipts.connect() as db:
        db.execute('INSERT INTO projects VALUES(?,?,?)', ('demo', str(manifest), 'existing-digest'))
    actual = process.asyncio.create_subprocess_exec
    calls = []
    async def spawn(*argv, **kwargs):
        calls.append(argv)
        return await actual(sys.executable, '-c', f'raise SystemExit({exit_code})', **kwargs)
    monkeypatch.setattr(process.asyncio, 'create_subprocess_exec', spawn)
    removed = []
    class Manager:
        def __init__(self, *args, **kwargs): pass
        def remove_project_routes(self, project): removed.append(project)
    monkeypatch.setattr(stop_application, 'IngressManager', Manager)
    with TestClient(client=("10.77.0.2", 50000), app=create_app(tmp_path, TOKEN), headers=HEADERS) as client:
        response = client.post('/v1/projects/demo/down', json={'commandId': 'down'})
        assert response.status_code == 202
        assert wait(client, 'down')['status'] == expected
    assert removed == (['demo'] if exit_code == 0 else [])
    assert 'platform.managed' in calls[0][2]
    assert 'Project contains unmanaged containers' in calls[0][2]
    assert '--volumes' not in calls[0][-1]
