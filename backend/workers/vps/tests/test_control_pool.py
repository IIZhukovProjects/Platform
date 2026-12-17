"""Parallel control consumers retain the per-host mutation lease."""

import pytest
from sqlalchemy import insert, select

from platform_backend.api.tests.support import store as store
from platform_backend.modules.vps.repository import hosts
from platform_backend.settings import Settings


def test_independent_hosts_progress_while_same_host_remains_exclusive(store):
    with store.engine.begin() as connection:
        original = dict(
            connection.execute(select(hosts).where(hosts.c.id == "vps_one"))
            .mappings()
            .one()
        )
        connection.execute(
            insert(hosts).values(
                **{**original, "id": "vps_two", "name": "two", "mesh_ip": "10.77.0.2"}
            )
        )
    first = store.enqueue("vps_one", "internet.transport.dispatch", {}, "first")
    same = store.enqueue("vps_one", "vps.command", {"argv": ["true"]}, "same-host")
    other = store.enqueue("vps_two", "internet.transport.dispatch", {}, "other-host")
    a = store.claim("pool-0", lane="control")
    b = store.claim("pool-1", lane="control")
    assert a["id"] == first["id"] and b["id"] == other["id"]
    assert store.claim("pool-2", lane="control") is None
    assert store.finish(a, "succeeded")
    assert store.claim("pool-2", lane="control")["id"] == same["id"]


@pytest.mark.parametrize("count", ["0", "17", "-1"])
def test_control_pool_rejects_unbounded_or_empty_configuration(count):
    with pytest.raises(ValueError, match="Control worker count"):
        Settings.load({"PLATFORM_CONTROL_WORKERS": count})


def test_control_pool_can_retain_single_consumer_and_has_bounded_default():
    assert Settings.load({}).control_workers == 4
    assert Settings.load({"PLATFORM_CONTROL_WORKERS": "1"}).control_workers == 1


def test_management_renewal_precedes_queued_data_but_keeps_host_exclusion(store):
    older = store.enqueue("vps_one", "internet.transport.dispatch", {}, "older-data")
    root = store.enqueue("vps_one", "agent.control.apply", {}, "management-renewal")
    first = store.claim("root-worker", lane="control")
    assert first["id"] == root["id"]
    assert store.claim("data-worker", lane="control") is None
    assert store.finish(first, "succeeded")
    assert store.claim("data-worker", lane="control")["id"] == older["id"]


def test_management_renewal_does_not_interrupt_an_active_data_writer(store):
    older = store.enqueue("vps_one", "internet.transport.dispatch", {}, "active-data")
    active = store.claim("data-worker", lane="control")
    assert active["id"] == older["id"]
    root = store.enqueue("vps_one", "agent.control.apply", {}, "queued-management")
    assert store.claim("root-worker", lane="control") is None
    assert store.finish(active, "succeeded")
    assert store.claim("root-worker", lane="control")["id"] == root["id"]


def test_two_inspect_jobs_share_host_but_mutation_waits_for_both(store):
    first = store.enqueue(
        "vps_one",
        "internet.transport.dispatch",
        {"probeId": "tprobe_" + "a" * 32},
        "probe-a",
    )
    second = store.enqueue(
        "vps_one",
        "internet.relay.dispatch",
        {"probeId": "rprobe_" + "b" * 32},
        "probe-b",
    )
    change = store.enqueue(
        "vps_one", "internet.transport.dispatch", {"probeId": None}, "configure"
    )
    a = store.claim("p0", lane="control")
    b = store.claim("p1", lane="control")
    assert (a["id"], b["id"]) == (first["id"], second["id"])
    assert store.claim("p2", lane="control") is None
    assert store.finish(a, "succeeded")
    assert store.claim("p2", lane="control") is None
    assert store.finish(b, "succeeded")
    assert store.claim("p2", lane="control")["id"] == change["id"]


def test_probe_concurrency_is_bounded_and_mutation_blocks_probes(store):
    mutation = store.enqueue(
        "vps_one", "internet.relay.dispatch", {"probeId": None}, "initial-config"
    )
    for i in range(3):
        store.enqueue(
            "vps_one",
            "internet.transport.dispatch",
            {"probeId": "tprobe_" + str(i) * 32},
            "inspect-" + str(i),
        )
    change = store.claim("mutator", lane="control")
    assert change["id"] == mutation["id"]
    assert store.claim("p0", lane="control") is None
    assert store.finish(change, "succeeded")
    a = store.claim("p0", lane="control")
    b = store.claim("p1", lane="control")
    assert a and b
    assert store.claim("p2", lane="control") is None
    assert store.finish(a, "succeeded")
    assert store.claim("p2", lane="control")


@pytest.mark.parametrize(
    "kind,body",
    [
        ("vps.command", {"probeId": "tprobe_" + "a" * 32}),
        ("internet.transport.dispatch", {}),
        ("internet.transport.dispatch", {"probeId": None}),
        ("internet.transport.dispatch", {"probeId": False}),
        ("internet.transport.dispatch", {"probeId": "tprobe_x"}),
        ("internet.transport.dispatch", {"probeId": "rprobe_" + "a" * 32}),
        ("internet.relay.dispatch", {"probeId": "tprobe_" + "a" * 32}),
    ],
)
def test_unrelated_or_malformed_jobs_never_get_read_only_sharing(store, kind, body):
    first = store.enqueue("vps_one", kind, body, "first-mutator")
    store.enqueue(
        "vps_one",
        "internet.transport.dispatch",
        {"probeId": "tprobe_" + "a" * 32},
        "valid-inspect",
    )
    a = store.claim("m", lane="control")
    assert a["id"] == first["id"]
    assert store.claim("p", lane="control") is None


def test_new_probes_cannot_starve_an_older_configuration_change(store):
    for suffix in ["a", "b"]:
        store.enqueue(
            "vps_one",
            "internet.transport.dispatch",
            {"probeId": "tprobe_" + suffix * 32},
            "inspect-" + suffix,
        )
    mutation = store.enqueue(
        "vps_one",
        "internet.relay.dispatch",
        {"probeId": None},
        "configure-after-inspects",
    )
    last = store.enqueue(
        "vps_one",
        "internet.transport.dispatch",
        {"probeId": "tprobe_" + "c" * 32},
        "later-inspect",
    )
    a = store.claim("p0", lane="control")
    b = store.claim("p1", lane="control")
    assert a and b
    assert store.finish(a, "succeeded")
    assert store.claim("p2", lane="control") is None
    assert store.finish(b, "succeeded")
    m = store.claim("m", lane="control")
    assert m["id"] == mutation["id"]
    assert store.claim("p2", lane="control") is None
    assert store.finish(m, "succeeded")
    assert store.claim("p2", lane="control")["id"] == last["id"]


@pytest.mark.parametrize(
    "reader_kind,writer_kind,body",
    [
        (
            "internet.transport.dispatch",
            "internet.relay.dispatch",
            {"deliveryId": "rdelivery_" + "a" * 32, "probeId": None},
        ),
        (
            "internet.relay.dispatch",
            "internet.transport.dispatch",
            {"batchId": "tbatch_" + "a" * 32, "nodeId": "vps_one", "probeId": None},
        ),
        (
            "internet.transport.dispatch",
            "internet.wg-forward.dispatch",
            {"deliveryId": "wgdelivery_" + "a" * 32},
        ),
        (
            "internet.relay.dispatch",
            "internet.wg-forward.dispatch",
            {"deliveryId": "wgdelivery_" + "a" * 32},
        ),
        (
            "internet.transport.dispatch",
            "internet.node.apply",
            {"workloadId": "ow_" + "a" * 32, "request": {"nodeId": "vps_one"}},
        ),
        (
            "internet.relay.dispatch",
            "internet.node.apply",
            {"workloadId": "ow_" + "a" * 32, "request": {"nodeId": "vps_one"}},
        ),
        (
            "internet.transport.dispatch",
            "internet.wg-sessions.read",
            {"workloadId": "ow_" + "a" * 32, "request": {"nodeId": "vps_one"}},
        ),
        (
            "internet.relay.dispatch",
            "internet.wg-sessions.read",
            {"workloadId": "ow_" + "a" * 32, "request": {"nodeId": "vps_one"}},
        ),
    ],
)
def test_immutable_inspection_progresses_behind_unrelated_typed_writer(
    store, reader_kind, writer_kind, body
):
    writer = store.enqueue("vps_one", writer_kind, body, "active-network-writer")
    probe_prefix = (
        "tprobe_" if reader_kind == "internet.transport.dispatch" else "rprobe_"
    )
    probes = [
        store.enqueue(
            "vps_one",
            reader_kind,
            {"probeId": probe_prefix + str(i) * 32},
            "new-read-" + str(i),
        )
        for i in range(3)
    ]
    next_writer = store.enqueue(
        "vps_one", "vps.command", {"argv": ["true"]}, "second-writer"
    )
    mutation = store.claim("m", lane="control")
    assert mutation["id"] == writer["id"]
    readers = [store.claim("r" + str(i), lane="control") for i in range(2)]
    assert [r["id"] for r in readers] == [p["id"] for p in probes[:2]]
    assert store.claim("third-read", lane="control") is None
    assert store.finish(mutation, "succeeded")
    # A writer still cannot start behind unfinished inspections.
    assert store.finish(readers[0], "succeeded")
    last = store.claim("third-read", lane="control")
    assert last["id"] == probes[2]["id"]
    assert store.claim("second-writer", lane="control") is None
    for row in (readers[1], last):
        assert store.finish(row, "succeeded")
    assert store.claim("second-writer", lane="control")["id"] == next_writer["id"]


@pytest.mark.parametrize(
    "kind,body,probe_kind",
    [
        (
            "internet.transport.dispatch",
            {"batchId": "tbatch_" + "a" * 32, "probeId": None},
            "internet.transport.dispatch",
        ),
        (
            "internet.relay.dispatch",
            {"deliveryId": "rdelivery_" + "a" * 32, "probeId": None},
            "internet.relay.dispatch",
        ),
        ("agent.upgrade", {"version": "0.2.8"}, "internet.transport.dispatch"),
        (
            "vps.command",
            {"argv": ["true"], "deliveryId": "wgdelivery_" + "a" * 32},
            "internet.transport.dispatch",
        ),
        (
            "internet.relay.dispatch",
            {"deliveryId": "rdelivery_bad", "probeId": None},
            "internet.transport.dispatch",
        ),
        (
            "internet.node.apply",
            {"workloadId": "wrong", "request": {"nodeId": "vps_one"}},
            "internet.transport.dispatch",
        ),
        (
            "internet.wg-sessions.read",
            {"workloadId": "ow_" + "a" * 32, "request": {"nodeId": "vps_other"}},
            "internet.transport.dispatch",
        ),
        (
            "internet.node.apply",
            {"workloadId": "ow_" + "a" * 32},
            "internet.relay.dispatch",
        ),
    ],
)
def test_same_module_or_untyped_mutation_still_excludes_inspection(
    store, kind, body, probe_kind
):
    mutation = store.enqueue("vps_one", kind, body, "exclusive-change")
    prefix = "tprobe_" if probe_kind == "internet.transport.dispatch" else "rprobe_"
    store.enqueue(
        "vps_one", probe_kind, {"probeId": prefix + "b" * 32}, "inspect-after-change"
    )
    assert store.claim("m", lane="control")["id"] == mutation["id"]
    assert store.claim("r", lane="control") is None


@pytest.mark.parametrize(
    "writer_kind,writer_body",
    [
        (
            "internet.relay.dispatch",
            {"deliveryId": "rdelivery_" + "a" * 32, "probeId": None},
        ),
        (
            "internet.node.apply",
            {"workloadId": "ow_" + "a" * 32, "request": {"nodeId": "vps_one"}},
        ),
        (
            "internet.wg-sessions.read",
            {"workloadId": "ow_" + "a" * 32, "request": {"nodeId": "vps_one"}},
        ),
    ],
)
def test_concurrent_inspection_admission_behind_writer_on_postgres(
    tmp_path, store, writer_kind, writer_body
):
    import os
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4

    from sqlalchemy import create_engine

    from platform_backend.modules.vps.repository import Store

    url = os.environ.get("PLATFORM_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set PLATFORM_TEST_POSTGRES_URL for actual PostgreSQL admission")
    admin = create_engine(url)
    schema = "inspection_queue_" + uuid4().hex
    target = None
    with admin.begin() as c:
        c.exec_driver_sql("CREATE SCHEMA " + schema)
    try:
        from cryptography.fernet import Fernet

        target = Store(
            admin.url.update_query_dict({"options": "-csearch_path=" + schema}),
            key=Fernet.generate_key(),
            state_dir=tmp_path / "pg",
        )
        with store.engine.connect() as c:
            host = dict(
                c.execute(select(hosts).where(hosts.c.id == "vps_one")).mappings().one()
            )
        with target.engine.begin() as c:
            c.execute(insert(hosts).values(**host))
        change = target.enqueue("vps_one", writer_kind, writer_body, "typed-change")
        for i in range(3):
            target.enqueue(
                "vps_one",
                "internet.transport.dispatch",
                {"probeId": "tprobe_" + str(i) * 32},
                "probe-" + str(i),
            )
        target.enqueue(
            "vps_one", "vps.command", {"argv": ["true"]}, "generic-next-writer"
        )
        mutation = target.claim("writer", lane="control")
        assert mutation["id"] == change["id"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            claims = list(
                pool.map(
                    lambda i: target.claim("reader-" + str(i), lane="control"), range(4)
                )
            )
        readers = [row for row in claims if row is not None]
        assert len(readers) == 2 and len({row["id"] for row in readers}) == 2
        assert target.claim("another", lane="control") is None
        assert target.finish(mutation, "succeeded")
        assert target.claim("writer-after", lane="control") is None
        for reader in readers:
            assert target.finish(reader, "succeeded")
        last = target.claim("last-reader", lane="control")
        assert last["kind"] == "internet.transport.dispatch"
        assert target.claim("writer-after", lane="control") is None
        assert target.finish(last, "succeeded")
        assert target.claim("writer-after", lane="control")["kind"] == "vps.command"
    finally:
        if target is not None:
            target.engine.dispose()
        with admin.begin() as c:
            c.exec_driver_sql("DROP SCHEMA " + schema + " CASCADE")
        admin.dispose()
