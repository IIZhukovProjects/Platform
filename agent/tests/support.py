import time

import pytest

TOKEN = "test-agent-token-that-is-not-a-production-secret"
HEADERS = {"Authorization": "Bearer " + TOKEN}


def wait(client, identity):
    for _ in range(150):
        response = client.get("/v1/commands/" + identity)
        assert response.status_code == 200, response.text
        if response.json()["status"] not in ("queued", "running"):
            return response.json()
        time.sleep(0.02)
    pytest.fail("Command did not finish")
