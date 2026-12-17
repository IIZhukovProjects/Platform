"""Configurable inspection capacity retains serialized writers and fair admission."""

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, insert, select

from platform_backend.api.tests.support import store as store
from platform_backend.modules.vps.repository import Store, hosts
from platform_backend.settings import Settings


def test_inspection_capacity_default_and_override():
    assert Settings.load({}).control_inspections_per_host == 2
    assert (
        Settings.load(
            {"PLATFORM_CONTROL_INSPECTIONS_PER_HOST": "4"}
        ).control_inspections_per_host
        == 4
    )


@pytest.mark.parametrize("value", ["0", "-1", "9"])
def test_inspection_capacity_rejects_unbounded_values(value):
    with pytest.raises(ValueError, match="Inspection capacity"):
        Settings.load({"PLATFORM_CONTROL_INSPECTIONS_PER_HOST": value})


@pytest.mark.parametrize("capacity", [1, 2, 4])
def test_capacity_bounds_readers_and_preserves_writer_fairness(store, capacity):
    store.config = replace(store.config, control_inspections_per_host=capacity)
    probes = [
        store.enqueue(
            "vps_one",
            "internet.transport.dispatch",
            {"probeId": "tprobe_" + str(i) * 32},
            "probe-" + str(i),
        )
        for i in range(capacity + 1)
    ]
    writer = store.enqueue("vps_one", "vps.command", {"argv": ["true"]}, "writer")
    late = store.enqueue(
        "vps_one", "internet.relay.dispatch", {"probeId": "rprobe_" + "a" * 32}, "late"
    )
    active = [store.claim("reader-" + str(i), lane="control") for i in range(capacity)]
    assert [row["id"] for row in active] == [row["id"] for row in probes[:capacity]]
    assert store.claim("overflow", lane="control") is None
    assert store.finish(active.pop(), "succeeded")
    last = store.claim("remaining", lane="control")
    assert last["id"] == probes[-1]["id"]
    assert store.finish(last, "succeeded")
    if active:
        assert store.claim("late-or-writer", lane="control") is None
    for row in active:
        assert store.finish(row, "succeeded")
    mutation = store.claim("writer", lane="control")
    assert mutation["id"] == writer["id"]
    assert store.claim("reader", lane="control") is None
    assert store.finish(mutation, "succeeded")
    assert store.claim("reader", lane="control")["id"] == late["id"]


def test_configured_capacity_is_atomic_on_postgres(tmp_path, store):
    url = os.environ.get("PLATFORM_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Requires actual PostgreSQL")
    admin = create_engine(url)
    schema = "inspection_capacity_" + uuid4().hex
    target = None
    with admin.begin() as connection:
        connection.exec_driver_sql("CREATE SCHEMA " + schema)
    try:
        target = Store(
            admin.url.update_query_dict({"options": "-csearch_path=" + schema}),
            key=Fernet.generate_key(),
            state_dir=tmp_path / "pg",
            config=replace(store.config, control_inspections_per_host=4),
        )
        with store.engine.connect() as connection:
            host = dict(
                connection.execute(select(hosts).where(hosts.c.id == "vps_one"))
                .mappings()
                .one()
            )
        with target.engine.begin() as connection:
            connection.execute(insert(hosts).values(**host))
        for i in range(7):
            target.enqueue(
                "vps_one",
                "internet.transport.dispatch",
                {"probeId": "tprobe_" + str(i) * 32},
                "probe-" + str(i),
            )
        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(
                pool.map(
                    lambda i: target.claim("reader-" + str(i), lane="control"), range(8)
                )
            )
        claims = [row for row in rows if row is not None]
        assert len(claims) == len({row["id"] for row in claims}) == 4
        assert target.claim("overflow", lane="control") is None
    finally:
        if target is not None:
            target.engine.dispose()
        with admin.begin() as connection:
            connection.exec_driver_sql("DROP SCHEMA " + schema + " CASCADE")
        admin.dispose()


@pytest.mark.parametrize(
    "kind,body",
    [
        ("internet.transport.dispatch", {"probeId": None}),
        ("vps.command", {"argv": ["true"]}),
        ("agent.upgrade", {"version": "0.2.8"}),
    ],
)
def test_raised_capacity_does_not_share_conflicting_mutations(store, kind, body):
    store.config = replace(store.config, control_inspections_per_host=4)
    mutation = store.enqueue("vps_one", kind, body, "exclusive-writer")
    store.enqueue(
        "vps_one",
        "internet.transport.dispatch",
        {"probeId": "tprobe_" + "a" * 32},
        "reader",
    )
    assert store.claim("writer", lane="control")["id"] == mutation["id"]
    assert store.claim("reader", lane="control") is None
