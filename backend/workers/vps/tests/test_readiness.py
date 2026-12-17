import httpx
import pytest

from platform_vps_worker import readiness as client


def test_http_readiness_wait_does_not_repeat_the_installer(monkeypatch):
    calls = []
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    def read():
        calls.append(True)
        if len(calls) < 3:
            raise httpx.ConnectError("process starting")
        return {"identity": "stable-agent", "version": client.AGENT_VERSION}

    assert client.await_identity(read)["identity"] == "stable-agent"
    assert len(calls) == 3
    with pytest.raises(client.AgentReadinessError):
        client.await_identity(
            lambda: (_ for _ in ()).throw(httpx.ConnectError("down")), timeout=0
        )
