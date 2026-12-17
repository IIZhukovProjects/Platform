import hashlib
import json

import pytest
from sqlalchemy import select

from platform_backend.api.tests.agent_support import TOKEN
from platform_backend.api.tests.agent_support import store as store
from platform_backend.api.tests.configuration_support import api as api
from platform_backend.api.tests.configuration_support import (
    initial_configuration as initial_configuration,
)
from platform_backend.api.tests.configuration_support import revision
from platform_backend.modules.vps import service as state
from platform_backend.modules.vps import state_repository as state_tables
from platform_vps_worker import worker


def test_worker_persists_snapshot_before_remote_effect_and_marks_real_applied(
    api, store, initial_configuration, monkeypatch
):
    calls = []

    class Agent:
        def __init__(self, url, token):
            self.spec = None
            assert token == TOKEN

        def request(self, method, path, data=None):
            calls.append((method, path))
            if method == "POST":
                sent = data["configuration"]
                self.spec = sent
                with store.engine.connect() as c:
                    row = (
                        c.execute(
                            select(state_tables.configs)
                            .where(state_tables.configs.c.host_id == "vps_one")
                            .order_by(state_tables.configs.c.generation.desc())
                        )
                        .mappings()
                        .first()
                    )
                assert store.decrypt(row["encrypted_spec"]) == sent
                assert row["generation"] == sent["generation"] == 2
                assert state.get_agent(store, "vps_one")["desired_generation"] == 2
                assert state.get_agent(store, "vps_one")["applied_generation"] == 1
                assert not sent["agent"]["terminalEnabled"]
                return {"commandId": data["commandId"], "status": "succeeded"}
            assert path == "/v1/configuration"
            return {
                "hostId": "vps_one",
                "phase": "applied",
                "appliedGeneration": 2,
                "desiredGeneration": 2,
                "digest": hashlib.sha256(
                    json.dumps(
                        self.spec, sort_keys=True, separators=(",", ":")
                    ).encode()
                ).hexdigest(),
                "drift": "in_sync",
                "stages": {},
            }

        def close(self):
            pass

    monkeypatch.setattr("platform_vps_worker.bootstrap.AgentClient", Agent)
    response = api.put(
        "/api/v1/vps/vps_one/configuration",
        json={"terminalEnabled": False},
        headers={"If-Match": f'"{revision(api)}"', "Idempotency-Key": "apply"},
    )
    assert response.status_code == 202
    assert worker.once(store, "worker")
    job = store.get_job(response.json()["data"]["id"])
    assert job["status"] == "succeeded"
    assert state.get_agent(store, "vps_one")["applied_generation"] == 2
    assert calls == [("POST", "/v1/configurations/apply"), ("GET", "/v1/configuration")]
    assert (
        api.get("/api/v1/vps/vps_one/configuration").json()["desired"]["spec"]["agent"][
            "token"
        ]
        == "<redacted>"
    )


def test_failed_configuration_never_claims_applied(
    api, store, initial_configuration, monkeypatch
):
    class Agent:
        def __init__(self, *args):
            pass

        def request(self, *args, **kwargs):
            return {"status": "failed"}

        def close(self):
            pass

    monkeypatch.setattr("platform_vps_worker.bootstrap.AgentClient", Agent)
    response = api.put(
        "/api/v1/vps/vps_one/configuration",
        json={"terminalEnabled": False},
        headers={"If-Match": f'"{revision(api)}"', "Idempotency-Key": "fail"},
    )
    assert response.status_code == 202
    worker.once(store, "worker")
    assert store.get_job(response.json()["data"]["id"])["status"] == "needs_attention"
    config = api.get("/api/v1/vps/vps_one/configuration").json()
    assert config["desiredGeneration"] == 2 and config["appliedGeneration"] == 1


@pytest.mark.parametrize("fault", ["generation", "digest", "host"])
def test_old_or_wrong_observed_config_is_never_marked_applied(
    api, store, initial_configuration, monkeypatch, fault
):
    class Agent:
        def __init__(self, *args):
            self.spec = None

        def request(self, method, path, data=None):
            if method == "POST":
                self.spec = data["configuration"]
                return {"status": "succeeded"}
            value = {
                "hostId": "vps_one",
                "phase": "applied",
                "appliedGeneration": 2,
                "desiredGeneration": 2,
                "digest": hashlib.sha256(
                    json.dumps(
                        self.spec, sort_keys=True, separators=(",", ":")
                    ).encode()
                ).hexdigest(),
                "drift": "in_sync",
            }
            if fault == "generation":
                value.update(appliedGeneration=1, desiredGeneration=1)
            elif fault == "digest":
                value["digest"] = "not-the-applied-config"
            else:
                value["hostId"] = "another-vps"
            return value

        def close(self):
            pass

    monkeypatch.setattr("platform_vps_worker.bootstrap.AgentClient", Agent)
    response = api.put(
        "/api/v1/vps/vps_one/configuration",
        json={"terminalEnabled": False},
        headers={
            "If-Match": f'"{revision(api)}"',
            "Idempotency-Key": "wrong-observed-" + fault,
        },
    )
    assert response.status_code == 202, response.text
    worker.once(store, "worker")
    assert store.get_job(response.json()["data"]["id"])["status"] == "needs_attention"
    assert state.get_agent(store, "vps_one")["applied_generation"] == 1


def test_configuration_lost_post_response_is_reconciled_by_receipt(
    store, initial_configuration, monkeypatch
):
    import httpx

    from platform_vps_worker.bootstrap import _http_apply

    calls = []
    sent = {}

    class Agent:
        def __init__(self, *args):
            pass

        def close(self):
            pass

        def request(self, method, path, data=None):
            calls.append((method, path))
            if method == "POST":
                sent.update(data["configuration"])
                raise httpx.ReadTimeout("response lost after durable receipt")
            if path.startswith("/v1/commands/"):
                return {"status": "succeeded"}
            return {
                "phase": "applied",
                "hostId": "vps_one",
                "desiredGeneration": sent["generation"],
                "appliedGeneration": sent["generation"],
                "drift": "in_sync",
                "digest": hashlib.sha256(
                    json.dumps(sent, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest(),
            }

    monkeypatch.setattr("platform_vps_worker.bootstrap.AgentClient", Agent)
    result = _http_apply({}, "vps_one", initial_configuration, store=store)
    assert result["phase"] == "applied"
    assert sum((method == "POST" for method, _ in calls)) == 1
    assert calls[1][1].startswith("/v1/commands/")
