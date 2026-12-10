"""The mock must expose the production paths, input schemas, headers and statuses."""

from fastapi.testclient import TestClient
from fastapi.routing import APIWebSocketRoute
from platform_backend.app import create_app as platform_app
from platform_backend.api.tests.support import store
from mock.app import create_app


def test_http_and_websocket_contracts_match_production(store):
    real = platform_app(store, "test-only-contract-token")
    mock = create_app(delay=0)
    try:
        expected, actual = real.openapi(), mock.openapi()
        assert actual["paths"] == expected["paths"]
        assert actual["components"] == expected["components"]
        streams = lambda app: {
            r.path for r in app.routes if isinstance(r, APIWebSocketRoute)
        }
        assert streams(real) == streams(mock)
        assert "/api/v1/auth/passkeys/login/options" not in actual["paths"]
        assert "/api/v1/auth/github/connect" not in actual["paths"]
        assert "/api/v1/projects" in actual["paths"]
    finally:
        mock.state.mock_runtime.close()


def test_no_legacy_mock_or_placeholder_routes_remain():
    with TestClient(create_app()) as client:
        for path in [
            "/api/v1/auth/passkeys",
            "/api/v1/auth/github/callback",
        ]:
            assert client.get(path).status_code == 404


def test_compact_read_routes_are_real_and_require_authentication():
    with TestClient(create_app()) as client:
        paths = ('/api/v1/deployments', '/api/v1/data-nodes', '/api/v1/observability/projects')
        for path in paths:
            assert client.get(path).status_code == 401
        login = client.post('/api/v1/auth/login', json={
            'login': 'admin', 'password': 'PlatformDemo2026!'})
        assert login.status_code == 200
        for path in paths:
            response = client.get(path)
            assert response.status_code == 200, response.text
        summary = client.get(paths[0]).json()
        assert set(summary) == {'projects', 'applications', 'environments', 'deliveries'}
