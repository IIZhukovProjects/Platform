from datetime import UTC, datetime

from platform_backend.api.tests.support import store as store  # noqa: PLC0414 - pytest fixture
from platform_backend.modules.observability.models import (
    ObservabilityZone,
    ZonePlacement,
)
from platform_backend.modules.observability.repository import ZoneRepository
from platform_backend.modules.vps.repository import hosts
from platform_vps_worker import bootstrap, worker
from platform_vps_worker.observability_dns import KIND, schedule_dns
from sqlalchemy import insert

from .test_control_dns import network as network  # noqa: PLC0414 - pytest fixtures
from .test_control_dns import publication as publication  # noqa: PLC0414 - pytest fixture


def test_dns_publishes_only_ready_placements_and_preserves_other_records(
    store, network, publication
):
    with store.engine.begin() as conn:
        conn.execute(
            insert(hosts).values(
                id="vps_other",
                name="other",
                mesh_ip="10.77.0.2",
                status="ready",
            )
        )
    repo = ZoneRepository(store)
    zone = ObservabilityZone(
        id="obs_example",
        name="Example",
        primary=ZonePlacement(vpsId="vps_one", failureDomain="dc-a"),
        recovery=ZonePlacement(vpsId="vps_other", failureDomain="dc-b"),
        status="pending",
        createdAt=datetime.now(UTC),
    )
    repo.create(
        zone, {"primary": store.host("vps_one"), "recovery": store.host("vps_other")}
    )
    schedule_dns(store, now=60)
    assert not store.has_pending_job("vps_one", KIND)
    for _ in range(2):
        deployment = store.claim("setup")
        assert store.finish(deployment, "succeeded", {"bundleVersion": 4})
    schedule_dns(store, now=60)
    schedule_dns(store, now=120)
    assert sum(job["kind"] == KIND for job in store.list_jobs()) == 1
    assert worker.once(store, "dns", lane="control")
    primary = "primary.obs-example.obs.platform.internal"
    recovery = "recovery.obs-example.obs.platform.internal"
    assert publication[-1]["dns_records"] == {
        **network["dns_records"],
        primary: "10.77.0.1",
        recovery: "10.77.0.2",
    }
    assert f"host-record={recovery},10.77.0.2" in bootstrap.dns_config(
        network["mesh_hub_ip"], network["dns_domain"], publication[-1]["dns_records"]
    )
    store.save_host("vps_other", status="detached")
    schedule_dns(store, now=180)
    assert worker.once(store, "dns", lane="control")
    assert publication[-1]["dns_records"] == {
        **network["dns_records"],
        primary: "10.77.0.1",
    }
