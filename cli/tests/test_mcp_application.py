import json

import anyio
import pytest
pytest.importorskip("mcp")
from mcp.shared.memory import create_connected_server_and_client_session
from platform_cli.mcp_server import create_server
from platform_cli.client import Client, private_write
import httpx


def test_secret_value_stays_in_vault_request_and_scope_is_checked(tmp_path, monkeypatch):
    from platform_cli import mcp_server
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path.endswith('/applications/app_one'):
            return httpx.Response(200, json={'id': 'app_one', 'projectId': 'project_one'})
        if request.url.path.endswith('/environments'):
            return httpx.Response(200, json=[{'id': 'env_one'}])
        if request.url.path.endswith('/services'):
            return httpx.Response(200, json=[{'id': 'svc_one'}])
        if request.url.path.endswith('/secrets'):
            body = json.loads(request.content)
            assert len(body['value']) == 64
            assert body['bindings'] == [{'projectId': 'project_one', 'applicationId': 'app_one',
                                        'environmentId': 'env_one', 'serviceId': 'svc_one', 'runtime': True}]
            return httpx.Response(201, json={'id': 'sec_one', 'name': body['name'], 'bindings': body['bindings']})
        return httpx.Response(404)

    monkeypatch.setattr(mcp_server, 'Client', lambda state: Client(state, transport=httpx.MockTransport(respond)))
    path = tmp_path/'profile/credentials.json'
    private_write(path, json.dumps({'url': 'https://platform.test', 'session': 'test', 'csrf': 'test'}))

    async def run():
        async with create_connected_server_and_client_session(create_server(path)) as session:
            args = {'application_id': 'app_one', 'environment_id': 'env_one', 'service_id': 'svc_one', 'name': 'Signing'}
            result = await session.call_tool('generate_application_secret', args)
            assert not result.isError
            plaintext = json.loads(requests[-1].content)['value']
            assert plaintext not in result.model_dump_json() and 'sec_one' in result.model_dump_json()
            count = len(requests)
            rejected = await session.call_tool('generate_application_secret', dict(args, environment_id='env_other'))
            assert rejected.isError
            assert all(r.method == 'GET' for r in requests[count:])
    anyio.run(run)


def test_removal_rejects_shared_database_cluster_before_write(tmp_path, monkeypatch):
    from platform_cli import mcp_server
    requests = []

    def respond(request):
        requests.append(request)
        if '/applications/' in request.url.path:
            return httpx.Response(200, json={'id': 'app_one', 'projectId': 'project_one'})
        return httpx.Response(200, json={'id': 'dc_shared', 'bindings': [{'applicationId': 'app_one'}, {'applicationId': 'app_other'}]})

    monkeypatch.setattr(mcp_server, 'Client', lambda state: Client(state, transport=httpx.MockTransport(respond)))
    path = tmp_path/'profile/credentials.json'
    private_write(path, json.dumps({'url': 'https://platform.test', 'session': 'test', 'csrf': 'test'}))

    async def run():
        async with create_connected_server_and_client_session(create_server(path)) as session:
            result = await session.call_tool('decommission_application_database', {
                'application_id': 'app_one', 'cluster_id': 'dc_shared', 'expected_revision': 1,
                'confirm_name': 'shared', 'idempotency_key': 'remove', 'delete_data': True})
            assert result.isError and all(r.method == 'GET' for r in requests)
    anyio.run(run)
