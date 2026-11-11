"""Stale owners cannot make a second effect or overwrite platform state."""

from dataclasses import replace
import json
import time
import pytest
from sqlalchemy import insert, update
from platform_backend.api.tests.support import store
from platform_backend.modules.vps.repository import hosts, jobs
from platform_backend.infrastructure.execution import guarded, checkpoint, LeaseLost
from platform_vps_worker.execution import JobExecution
from platform_vps_worker import worker


def second_host(store):
    row = store.host("vps_one")
    row.update(id="vps_two", name="two", mesh_ip="10.77.0.3")
    with store.engine.begin() as c:
        c.execute(insert(hosts).values(**row))


def expire(store, job):
    with store.engine.begin() as c:
        c.execute(
            update(jobs)
            .where(jobs.c.id == job["id"])
            .values(lease_until=time.time() - 1)
        )


def test_commands_on_different_hosts_run_concurrently_but_not_same_host(store):
    second_host(store)
    for host, key in [("vps_one", "1"), ("vps_one", "2"), ("vps_two", "3")]:
        store.enqueue(host, "vps.command", {"argv": ["true"]}, key)
    first = store.claim("one", lane="control")
    second = store.claim("two", lane="control")
    assert first["host_id"] != second["host_id"]
    assert store.claim("three", lane="control") is None


def test_shared_network_operations_remain_exclusive(store):
    second_host(store)
    store.enqueue("vps_one", "vps.configure", {}, "1")
    store.enqueue("vps_two", "network.dns", {}, "2")
    store.enqueue("vps_two", "vps.command", {"argv": ["true"]}, "3")
    assert store.claim("one", lane="control")["kind"] == "vps.configure"
    assert store.claim("two", lane="control")["kind"] == "vps.command"


def test_stale_execution_rejects_next_external_effect_and_all_database_mutations(store):
    store.enqueue("vps_one", "vps.command", {"argv": ["true"]}, "1")
    old = store.claim("old", lane="control")
    guard = JobExecution(store, old)
    checkpoint()
    expire(store, old)
    new = store.claim("new", lane="control")
    assert new["fence"] == old["fence"] + 1
    with guarded(guard):
        with pytest.raises(LeaseLost):
            checkpoint()
        with pytest.raises(LeaseLost):
            store.save_host("vps_one", status="failed")
        with pytest.raises(LeaseLost):
            store.save_network({"dns_records": {"lost": "10.77.0.1"}})
    assert store.host("vps_one")["status"] == "ready"
    assert "dns_records" not in store.network()
    assert store.finish(new, "succeeded")


def test_network_compare_and_swap_prevents_lost_updates(store):
    a, b = store.network(), store.network()
    a["dns_records"] = {"a": "10.77.0.1"}
    store.save_network(a)
    b["dns_records"] = {"b": "10.77.0.3"}
    with pytest.raises(ValueError, match="changed concurrently"):
        store.save_network(b)
    assert store.network()["dns_records"] == {"a": "10.77.0.1"}


def test_running_receipt_wait_is_bounded_without_claiming_remote_cancellation(
    store, monkeypatch
):
    from platform_vps_worker import jobs as implementations

    store.config = replace(store.config, command_wait_seconds=1)
    ticks = iter([0, 2])
    monkeypatch.setattr(implementations.time, "monotonic", lambda: next(ticks))

    class Agent:
        def __init__(self, *args):
            pass

        def request(self, *args):
            return {"status": "running"}

        def close(self):
            pass

    monkeypatch.setattr(worker, "AgentClient", Agent)
    task = store.enqueue("vps_one", "vps.command", {"argv": ["true"]}, "bounded")
    worker.once(store, "worker")
    result = store.get_job(task["id"])
    assert result["status"] == "needs_attention"
    assert result["error"] == "RECEIPT_WAIT_EXPIRED"
    assert json.loads(result["result"]) == {
        "commandId": task["id"],
        "remoteMayBeRunning": True,
    }


def test_lost_lease_does_not_finalize_or_audit_a_replacement_attempt(
    store, monkeypatch
):
    task = store.enqueue("vps_one", "vps.command", {"argv": ["true"]}, "stale")
    replacements = []

    def lose(store, job):
        with guarded(None):
            expire(store, job)
            replacements.append(store.claim("replacement", lane="control"))
        checkpoint()

    monkeypatch.setattr(worker, "run_job", lose)
    assert worker.once(store, "old")
    final = store.get_job(task["id"])
    assert (
        final["owner"] == "replacement"
        and final["status"] == "running"
        and final["fence"] == 2
    )
    assert store.finish(replacements[0], "succeeded", {"owned": True})
