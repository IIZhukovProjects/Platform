import json

import pytest

from platform_backend.api.tests.support import store as store
from platform_backend.infrastructure.vps.client import AgentHTTPError
from platform_backend.modules.vps import queries
from platform_vps_worker import worker


def test_observations_continue_while_control_job_owns_lease(store):
    command = store.enqueue("vps_one", "vps.command", {"argv": ["sleep", "30"]}, "long")
    active = store.claim("control", lane="control")
    assert active["id"] == command["id"]
    observed = store.enqueue("vps_one", "vps.observe", {}, "fresh")
    observer = store.claim("metrics", lane="observe")
    assert observer["id"] == observed["id"]
    assert store.claim("another-control", lane="control") is None
    store.enqueue("vps_one", "vps.observe", {}, "next")
    assert store.claim("other-metrics", lane="observe") is None
    assert store.finish(observer, "succeeded")
    assert store.claim("other-metrics", lane="observe") is not None


def test_late_observation_cannot_resurrect_detached_host(store, monkeypatch):
    class Client:
        def __init__(self, *args):
            pass

        def close(self):
            pass

        def request(self, *args, **kwargs):
            store.save_host("vps_one", status="detached")
            return {
                "agent": {
                    "identity": "remote",
                    "version": "0.2.0",
                    "configGeneration": 0,
                },
                "cpu": {"cores": 1},
            }

    monkeypatch.setattr(worker, "AgentClient", Client)
    operation = store.enqueue("vps_one", "vps.observe", {}, "late")
    worker.once(store, "observer", lane="observe")
    assert store.get_job(operation["id"])["status"] == "succeeded"
    assert (
        store.host("vps_one")["status"] == "detached"
        and store.host("vps_one")["observation"] == "{}"
    )


@pytest.mark.parametrize("legacy_agent", [False, True])
def test_periodic_probe_updates_snapshot_without_operations(
    store, monkeypatch, legacy_agent
):
    paths = []

    class Client:
        def __init__(self, *args):
            pass

        def close(self):
            pass

        def request(self, method, path):
            paths.append(path)
            if legacy_agent and path == "/v1/system/observation":
                raise AgentHTTPError(404)
            return {
                "agent": {
                    "identity": "remote",
                    "version": "0.2.1",
                    "configGeneration": 0,
                },
                "configuration": {
                    "phase": "applied",
                    "drift": "in_sync",
                    "stages": {"detail": "large"},
                },
                "docker": {"runningCount": 1, "containers": [{"Labels": "details"}]},
                **({} if legacy_agent else {"dataPortBlocks": [28000, 28032]}),
                "memory": {"availableBytes": 100},
                "observedAt": 123,
            }

    monkeypatch.setattr(worker, "AgentClient", Client)
    assert worker.observe_once(store)
    assert not worker.observe_once(store)
    assert paths == ["/v1/system/observation"] + (
        ["/v1/system"] if legacy_agent else []
    )
    sample = json.loads(store.host("vps_one")["observation"])
    assert sample["configuration"] == {"phase": "applied", "drift": "in_sync"}
    assert sample["docker"] == {"runningCount": 1}
    if legacy_agent:
        assert "dataPortBlocks" not in sample
    else:
        assert sample["dataPortBlocks"] == [28000, 28032]
    assert len(queries.observation_records(store, "vps_one")) == 1
    assert not queries.audit_records(store, "vps_one")
    assert not store.list_jobs()
