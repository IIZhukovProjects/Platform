import hashlib
import json
from pathlib import Path

import pytest

import agent
from agent.src.infrastructure.software_installer import GATE_FEATURE, REGISTRY_FEATURE
from platform_backend.api.tests.agent_support import api as api
from platform_backend.api.tests.agent_support import bridge as bridge
from platform_backend.api.tests.agent_support import store as store
from platform_backend.infrastructure.vps.enrollment import agent_archive
from platform_backend.modules.vps import repository
from platform_backend.modules.vps import service as state
from platform_vps_worker import agents, software_upgrade


def test_legacy_and_software_idempotency_payloads_cannot_alias(api, store):
    current = state.ensure_agent(store, "vps_one")
    headers = {"If-Match": f'"{current["revision"]}"', "Idempotency-Key": "once"}
    path = "/api/v1/vps/vps_one/agent/upgrade"
    digest = "f" * 64
    for invalid in (
        {"mode": "software-only"},
        {"mode": "software-only", "sourceSha256": digest.upper()},
        {"mode": "software-only", "sourceSha256": digest, "version": "0.2.6"},
        {
            "mode": "software-only",
            "sourceSha256": digest,
            "url": "https://example.invalid/bundle",
        },
        {"sourceSha256": digest},
    ):
        assert api.post(path, headers=headers, json=invalid).status_code == 422
    body = {"mode": "software-only", "sourceSha256": digest}
    initial = api.post(path, headers=headers, json=body)
    assert initial.status_code == 202, initial.text
    replay = api.post(path, headers=headers, json=body)
    assert replay.status_code == 202
    assert replay.json()["data"] == initial.json()["data"]
    assert replay.json()["entities"] == initial.json()["entities"]
    assert api.post(path, headers=headers, json={}).status_code == 409
    operation = store.claim("fixture")
    assert json.loads(operation["input"]) == {**body, "version": state.AGENT_VERSION}
    assert (
        operation["actor_user_id"] is None
    )  # The trusted control actor has no human session.
    audit = repository.audit_records(store, "vps_one", 20)
    assert any(
        json.loads(row["details"]).get("actorUserId") == "service:control"
        for row in audit
    )


def test_lost_ssh_submit_reply_only_polls_original_receipt(store, bridge, monkeypatch):
    client, _ = bridge
    host = store.host("vps_one")
    public = json.loads(host["public"])
    public["hostKeyFingerprint"] = "SHA256:fixture-pin"
    store.save_host(host["id"], public=json.dumps(public), status="ready")
    current = state.ensure_agent(store, host["id"])
    token = store.decrypt(host["credential"])["agent_token"]
    identity = client.get(
        "/v1/identity", headers={"Authorization": "Bearer " + token}
    ).json()
    state.observe_agent(store, host["id"], identity)
    digest = hashlib.sha256(
        agent_archive(Path(agent.__file__).resolve().parent)
    ).hexdigest()
    operation = store.enqueue(
        host["id"],
        "agent.upgrade",
        {
            "mode": "software-only",
            "version": state.AGENT_VERSION,
            "sourceSha256": digest,
        },
        "software-fixture",
    )
    job = store.claim("worker")
    assert job["id"] == operation["id"]

    class SSH:
        def close(self):
            pass

    def connect(spec, state_dir):
        assert spec["expected_fingerprint"] == "SHA256:fixture-pin"
        return SSH(), spec["expected_fingerprint"]

    installed = {**identity, "bootId": "new boot"}
    winner = {
        "hostId": host["id"],
        "jobId": job["id"],
        "sourceSha256": digest,
        "version": state.AGENT_VERSION,
        "status": "succeeded",
        "sourceMatches": True,
        "installed": installed,
    }
    invocations = []

    def remote(client, program, action, operation_id, body):
        assert operation_id == job["id"]
        invocations.append(action)
        if invocations == ["status"]:
            return None
        if action == "submit":
            assert body["sourceSha256"] == digest
            assert token not in json.dumps(body)
            assert any(
                row["key"] == "software-submission"
                for row in state.operation_steps(store, job["id"])
            )
            raise OSError("fixture reply lost")
        return winner

    def no_bootstrap(*args, **kwargs):
        pytest.fail("Software-only update entered ordinary bootstrap")

    class Agent:
        def __init__(self, *args):
            pass

        def request(self, method, path, data):
            assert method == "GET"
            if path == "/v1/data/capabilities":
                return {"version": 1, "features": [GATE_FEATURE, REGISTRY_FEATURE]}
            return installed if len(invocations) > 2 else identity

        def close(self):
            pass

    monkeypatch.setattr(software_upgrade, "connect_ssh", connect)
    monkeypatch.setattr(software_upgrade, "remote_call", remote)
    monkeypatch.setattr(software_upgrade.time, "sleep", lambda _: None)
    monkeypatch.setattr(agents, "AgentClient", Agent)
    monkeypatch.setattr(agents, "bootstrap_configuration", no_bootstrap)
    monkeypatch.setattr("platform_vps_worker.bootstrap.bootstrap_host", no_bootstrap)
    result = agents.run_agent_job(store, job)
    assert invocations == ["status", "submit", "status"]
    assert result["softwareStatus"] == "succeeded"
    assert result["sourceSha256"] == digest
    assert result["remoteIdentity"] == identity["identity"]
    assert store.host(host["id"])["credential"] == host["credential"]
    assert (
        state.get_agent(store, host["id"])["credential_generation"]
        == current["credential_generation"]
    )
    assert agents.run_agent_job(store, job)["softwareStatus"] == "succeeded"
    assert invocations == ["status", "submit", "status", "status"]
