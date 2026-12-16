import httpx
from platform_cli.client import Client


def test_grafana_preparation_keeps_session_on_platform_and_does_not_follow_redirect():
    requests = []
    def handler(request):
        requests.append(request)
        assert str(request.url) == 'https://platform.test/api/v1/grafana/oauth/launch'
        assert request.headers['Cookie'] == 'platform_session=test-session'
        return httpx.Response(303, headers={'Location': 'https://grafana.test/login/generic_oauth'})
    client = Client({'url': 'https://platform.test', 'session': 'test-session'}, transport=httpx.MockTransport(handler))
    try:
        assert client.prepare_grafana()['prepared'] is True
        assert len(requests) == 1
    finally:
        client.close()
