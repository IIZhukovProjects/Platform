import pytest
from sqlalchemy import select

from agent.src.modules.identity import reset_token_state
from platform_backend.api.tests.agent_support import TOKEN
from platform_backend.api.tests.agent_support import api as api
from platform_backend.api.tests.agent_support import bridge as bridge
from platform_backend.api.tests.agent_support import store as store
from platform_backend.modules.vps import service as state
from platform_backend.modules.vps import state_repository as state_tables
from platform_vps_worker.agents import run_agent_job


def test_controller_rotates_real_agent_and_replays_without_second_rotation(
    store, bridge
):
    client, root = bridge
    state.ensure_agent(store, "vps_one")
    job = store.enqueue(
        "vps_one", "agent.rotate-credential", {"version": "0.2.1"}, "rotation"
    )
    job = store.claim("worker")
    result = run_agent_job(store, job)
    assert result["credentialGeneration"] == 2
    active = store.decrypt(store.host("vps_one")["credential"])["agent_token"]
    assert active != TOKEN
    assert (
        client.get(
            "/v1/identity", headers={"Authorization": "Bearer " + TOKEN}
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/v1/identity", headers={"Authorization": "Bearer " + active}
        ).status_code
        == 200
    )
    assert run_agent_job(store, job)["credentialGeneration"] == 2
    with store.engine.connect() as c:
        raw = "".join(
            (
                str(dict(r))
                for r in c.execute(select(state_tables.audit_events)).mappings()
            )
        )
    assert active not in raw and TOKEN not in raw


def test_controller_revoke_blocks_agent_and_persists_status(store, bridge, api):
    job = store.enqueue("vps_one", "agent.revoke", {"version": "0.2.1"}, "revoke")
    job = store.claim("worker")
    assert run_agent_job(store, job)["revoked"]
    client, _ = bridge
    assert (
        client.get(
            "/v1/system", headers={"Authorization": "Bearer " + TOKEN}
        ).status_code
        == 401
    )
    record = state.get_agent(store, "vps_one")
    assert record["status"] == "revoked"
    response = api.post(
        "/api/v1/vps/vps_one/agent/check",
        json={},
        headers={"If-Match": f'"{record["revision"]}"', "Idempotency-Key": "check"},
    )
    assert response.status_code == 409
    state.observe_agent(
        store, "vps_one", {"identity": record["remote_identity"], "version": "0.2.1"}
    )
    assert state.get_agent(store, "vps_one")["status"] == "revoked"


def test_failed_agent_action_records_safe_step_events(store, monkeypatch):
    class Broken:
        def __init__(self, *args):
            pass

        def request(self, *args):
            raise RuntimeError("private-provider-token-should-not-escape")

        def close(self):
            pass

    monkeypatch.setattr("platform_vps_worker.agents.AgentClient", Broken)
    job = store.enqueue("vps_one", "agent.check", {"version": "0.2.1"}, "bad")
    job = store.claim("worker")
    with pytest.raises(RuntimeError):
        run_agent_job(store, job)
    with store.engine.connect() as c:
        rows = list(c.execute(select(state_tables.step_events)).mappings())
    assert rows[-1]["status"] == "needs_attention"
    assert "private-provider-token" not in str(rows)


def test_default_upgrade_api_uses_pinned_bootstrap_and_durable_spec_callback(
    store, bridge, api, monkeypatch
):
    called = []

    def install(host, config):
        assert config["agent_version"] == state.AGENT_VERSION
        saved = config["_persist_spec"](
            host["id"],
            {
                "hostId": host["id"],
                "generation": 10,
                "agent": {"token": host["agent_token"]},
            },
        )
        called.append(saved)
        return {"agent_url": "http://agent"}

    monkeypatch.setattr("platform_vps_worker.bootstrap.bootstrap_host", install)
    record = state.ensure_agent(store, "vps_one")
    response = api.post(
        "/api/v1/vps/vps_one/agent/upgrade",
        json={},
        headers={
            "If-Match": '"' + str(record["revision"]) + '"',
            "Idempotency-Key": "default-upgrade",
        },
    )
    assert response.status_code == 202, response.text
    job = store.claim("worker")
    assert run_agent_job(store, job)["observedVersion"] == state.AGENT_VERSION
    assert called[0]["generation"] == 1
    assert state.get_agent(store, "vps_one")["desired_generation"] == 1


def test_explicit_ssh_reenrollment_accepts_replacement_agent_identity(
    store, bridge, monkeypatch
):
    client, path = bridge
    state.ensure_agent(store, "vps_one")
    from sqlalchemy import update

    with store.engine.begin() as connection:
        connection.execute(
            update(state_tables.agents)
            .where(state_tables.agents.c.host_id == "vps_one")
            .values(
                remote_identity="lost-device-identity",
                status="revoked",
                desired_status="revoked",
            )
        )

    def install(host, config):
        reset_token_state(path, host["agent_token"])
        return {"agent_url": "http://agent"}

    monkeypatch.setattr("platform_vps_worker.bootstrap.bootstrap_host", install)
    store.enqueue(
        "vps_one", "agent.re-enroll", {"version": state.AGENT_VERSION}, "replacement"
    )
    claimed = store.claim("worker")
    result = run_agent_job(store, claimed)
    assert result["remoteIdentity"] != "lost-device-identity"
    assert result["desiredStatus"] == "active"


def test_native_release_versions_are_aligned():
    import tomllib
    from pathlib import Path

    from agent.src.modules.identity import VERSION
    from platform_backend.api.vps.requests import AgentAction

    package = Path(__file__).resolve().parents[4] / "agent/pyproject.toml"
    assert VERSION == state.AGENT_VERSION == AgentAction().version == "0.2.10"
    assert AgentAction(version=VERSION).version == VERSION
    assert tomllib.loads(package.read_text())["project"]["version"] == VERSION


def test_new_backend_does_not_implicitly_upgrade_existing_native_agents(store, api):
    import json
    import time

    from sqlalchemy import update

    state.ensure_agent(store, "vps_one")
    with store.engine.begin() as c:
        c.execute(
            update(state_tables.agents)
            .where(state_tables.agents.c.host_id == "vps_one")
            .values(
                desired_version="0.2.4",
                observed_version="0.2.4",
                status="ready",
                remote_identity="existing-native",
                last_seen=time.time(),
            )
        )
    unchanged = state.ensure_agent(store, "vps_one")
    assert (
        unchanged["desired_version"] == "0.2.4"
        and unchanged["observed_version"] == "0.2.4"
    )
    credential = store.host("vps_one")["credential"]
    response = api.post(
        "/api/v1/vps/vps_one/agent/upgrade",
        json={},
        headers={
            "If-Match": '"' + str(unchanged["revision"]) + '"',
            "Idempotency-Key": "explicit-current-version",
        },
    )
    assert response.status_code == 202, response.text
    record = state.ensure_agent(store, "vps_one")
    assert (
        record["desired_version"] == state.AGENT_VERSION
        and record["observed_version"] == "0.2.4"
    )
    assert (
        record["remote_identity"] == "existing-native"
        and store.host("vps_one")["credential"] == credential
    )
    with store.engine.connect() as c:
        from platform_backend.modules.vps.repository import jobs

        job = (
            c.execute(select(jobs).where(jobs.c.kind == "agent.upgrade"))
            .mappings()
            .one()
        )
        assert (
            json.loads(job["input"]) == {"version": state.AGENT_VERSION}
            and job["status"] == "queued"
        )


@pytest.mark.parametrize("action", ["check", "restart", "rotate-credential", "revoke"])
def test_non_install_actions_keep_the_existing_agent_target_version(store, api, action):
    import time

    from sqlalchemy import update

    state.ensure_agent(store, "vps_one")
    with store.engine.begin() as c:
        c.execute(
            update(state_tables.agents)
            .where(state_tables.agents.c.host_id == "vps_one")
            .values(
                desired_version="0.2.4",
                observed_version="0.2.4",
                status="ready",
                remote_identity="existing-native",
                last_seen=time.time(),
            )
        )
    before = state.ensure_agent(store, "vps_one")
    response = api.post(
        "/api/v1/vps/vps_one/agent/" + action,
        json={},
        headers={
            "If-Match": '"' + str(before["revision"]) + '"',
            "Idempotency-Key": "preserve-version-" + action,
        },
    )
    assert response.status_code == 202, response.text
    after = state.ensure_agent(store, "vps_one")
    assert after["desired_version"] == after["observed_version"] == "0.2.4"
    assert after["remote_identity"] == "existing-native"
