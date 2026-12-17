"""The already permitted typed reader/writer overlap is independent of arrival order."""

import pytest

from platform_backend.api.tests.support import store as store
from platform_backend.modules.network.tests.test_receipt_transactions import (
    postgres_system as postgres_system,
)


@pytest.fixture(params=["sqlite", "postgres"])
def queue(request):
    if request.param == "sqlite":
        return request.getfixturevalue("store"), "vps_one"
    return request.getfixturevalue("postgres_system").store, "ru1"


def probe(s, host, kind, key):
    prefix = "tprobe_" if kind == "internet.transport.dispatch" else "rprobe_"
    return s.enqueue(host, kind, {"probeId": prefix + key * 32}, "probe-" + key)


@pytest.mark.parametrize(
    "reader,writer,reference",
    [
        ("internet.transport.dispatch", "internet.relay.dispatch", "relay"),
        ("internet.relay.dispatch", "internet.transport.dispatch", "transport"),
        ("internet.transport.dispatch", "internet.wg-forward.dispatch", "forward"),
        ("internet.relay.dispatch", "internet.wg-forward.dispatch", "forward"),
        ("internet.transport.dispatch", "internet.node.apply", "node"),
        ("internet.relay.dispatch", "internet.node.apply", "node"),
    ],
)
def test_unrelated_typed_writer_can_start_after_active_inspection(
    queue, reader, writer, reference
):
    s, host = queue
    body = {
        "relay": {"deliveryId": "rdelivery_" + "a" * 32, "probeId": None},
        "transport": {"batchId": "tbatch_" + "a" * 32, "nodeId": host, "probeId": None},
        "forward": {"deliveryId": "wgdelivery_" + "a" * 32},
        "node": {"workloadId": "ow_" + "a" * 32, "request": {"nodeId": host}},
    }[reference]
    first = probe(s, host, reader, "a")
    active = s.claim("reader", lane="control")
    assert active["id"] == first["id"]
    change = s.enqueue(host, writer, body, "unrelated-writer")
    claimed = s.claim("writer", lane="control")
    assert claimed is not None and claimed["id"] == change["id"]
    generic = s.enqueue(host, "vps.command", {"argv": ["true"]}, "generic-must-wait")
    assert s.claim("other-writer", lane="control") is None
    assert s.finish(active, "succeeded")
    assert s.claim("other-writer", lane="control") is None
    assert s.finish(claimed, "succeeded")
    assert s.claim("generic", lane="control")["id"] == generic["id"]


def test_waiting_unrelated_writer_does_not_block_second_inspection(queue):
    s, host = queue
    first = s.enqueue(
        host,
        "internet.relay.dispatch",
        {"deliveryId": "rdelivery_" + "a" * 32, "probeId": None},
        "first-writer",
    )
    writer = s.claim("first-writer", lane="control")
    assert writer["id"] == first["id"]
    one = probe(s, host, "internet.transport.dispatch", "a")
    reader = s.claim("r1", lane="control")
    assert reader["id"] == one["id"]
    next_writer = s.enqueue(
        host,
        "internet.wg-forward.dispatch",
        {"deliveryId": "wgdelivery_" + "b" * 32},
        "waiting-writer",
    )
    two = probe(s, host, "internet.transport.dispatch", "b")
    second = s.claim("r2", lane="control")
    assert second is not None and second["id"] == two["id"]
    probe(s, host, "internet.transport.dispatch", "c")
    assert s.claim("r3", lane="control") is None
    assert s.finish(writer, "succeeded")
    change = s.claim("next-writer", lane="control")
    assert change is not None and change["id"] == next_writer["id"]
    assert s.claim("r3", lane="control") is None
    assert s.finish(reader, "succeeded")
    assert s.claim("r3", lane="control") is not None


def test_older_conflicting_writer_keeps_priority_without_blocking_other_module(queue):
    s, host = queue
    first = probe(s, host, "internet.transport.dispatch", "a")
    active = s.claim("first-reader", lane="control")
    assert active["id"] == first["id"]
    change = s.enqueue(
        host,
        "internet.transport.dispatch",
        {"batchId": "tbatch_" + "a" * 32, "nodeId": host, "probeId": None},
        "same-module-change",
    )
    later = probe(s, host, "internet.transport.dispatch", "b")
    unrelated = probe(s, host, "internet.relay.dispatch", "c")
    reader = s.claim("other-module-reader", lane="control")
    assert reader is not None and reader["id"] == unrelated["id"]
    assert s.claim("blocked", lane="control") is None
    assert s.finish(active, "succeeded")
    writer = s.claim("older-writer", lane="control")
    assert writer["id"] == change["id"]
    assert s.claim("same-module-reader", lane="control") is None
    assert s.finish(writer, "succeeded")
    assert s.claim("later-reader", lane="control")["id"] == later["id"]


def test_parallel_reverse_admission_on_postgres_is_one_writer_and_two_readers(
    postgres_system,
):
    from concurrent.futures import ThreadPoolExecutor

    s = postgres_system.store
    host = "ru1"
    first = probe(s, host, "internet.transport.dispatch", "a")
    active = s.claim("active-reader", lane="control")
    assert active["id"] == first["id"]
    change = s.enqueue(
        host,
        "internet.wg-forward.dispatch",
        {"deliveryId": "wgdelivery_" + "a" * 32},
        "new-typed-writer",
    )
    next_probe = probe(s, host, "internet.transport.dispatch", "b")
    probe(s, host, "internet.transport.dispatch", "c")
    s.enqueue(host, "vps.command", {"argv": ["true"]}, "generic-next-writer")
    with ThreadPoolExecutor(max_workers=6) as pool:
        claims = [
            j
            for j in pool.map(
                lambda i: s.claim("parallel-" + str(i), lane="control"), range(6)
            )
            if j is not None
        ]
    assert {j["id"] for j in claims} == {change["id"], next_probe["id"]}
    assert len(claims) == 2 and s.claim("excess", lane="control") is None
    writer = next(j for j in claims if j["id"] == change["id"])
    assert s.finish(writer, "succeeded")
    # Two remaining readers continue excluding the queued generic writer.
    assert s.claim("generic-too-early", lane="control") is None
