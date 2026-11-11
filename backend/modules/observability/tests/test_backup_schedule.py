import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from platform_backend.api.tests.support import store as store  # noqa: PLC0414 - pytest fixture
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.observability.backup_schedule import BackupSchedules
from platform_backend.modules.observability.journal_backups import JournalBackups
from platform_backend.modules.observability.models import (
    ObservabilityZone,
    ZonePlacement,
)
from platform_backend.modules.observability.repository import (
    BUNDLE_VERSION,
    ZoneRepository,
)
from platform_backend.modules.vps.repository import hosts
from sqlalchemy import insert


def test_schedule_retries_on_other_site_and_retains_recovery_points(store):
    with store.engine.begin() as connection:
        for number in (2, 3):
            connection.execute(
                insert(hosts).values(
                    id=f"vps_{number}",
                    name=f"node_{number}",
                    mesh_ip=f"10.77.0.{number}",
                    status="ready",
                )
            )
    repo = ZoneRepository(store)
    zone = ObservabilityZone(
        id="obs_test",
        name="Test",
        primary=ZonePlacement(vpsId="vps_one", failureDomain="dc-a"),
        recovery=ZonePlacement(vpsId="vps_2", failureDomain="dc-b"),
        status="pending",
        createdAt=datetime.now(UTC),
    )
    repo.create(
        zone,
        {
            "primary": store.host("vps_one"),
            "recovery": store.host("vps_2"),
        },
    )
    for _ in range(2):
        job = store.claim("deployment")
        assert store.finish(job, "succeeded", {"bundleVersion": BUNDLE_VERSION})
    backups = JournalBackups(repo)
    schedule = BackupSchedules(backups)
    admin = Principal("test", True)
    target = ZonePlacement(vpsId="vps_3", failureDomain="dc-c")
    assert (
        schedule.configure(admin, zone.id, "primary", target, True)["freshness"]
        == "unknown"
    )
    now = time.time() + 1
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(lambda _: schedule.tick(now=now), range(2)))
    assert store.claim("control", lane="control") is None
    failed = store.claim("backup", lane="obs-backup")
    assert failed["host_id"] == "vps_one"
    assert store.claim("parallel") is None
    assert store.finish(failed, "needs_attention")
    schedule.tick(now=now + 120)
    first = store.claim("backup")
    assert first["host_id"] == "vps_2"

    def complete(job, captured):
        assert store.finish(
            job,
            "succeeded",
            {
                "snapshotStartedAt": captured,
                "artifactId": job["id"],
                "targetVpsId": "vps_3",
            },
        )

    complete(first, now + 120)
    assert schedule.status(admin, zone.id, now=now + 420)["freshness"] == "fresh"
    assert schedule.status(admin, zone.id, now=now + 420.1)["freshness"] == "stale"
    restore = backups.restore(admin, zone.id, "recovery", first["id"], "pin")
    pinned = store.claim("restore")
    assert pinned["id"] == restore["operationId"]
    for slot in (240, 360, 480):
        schedule.tick(now=now + slot)
        job = store.claim("backup")
        assert job["kind"] == "observability.journal-backup"
        assert job["host_id"] == "vps_one"
        complete(job, now + slot)
    schedule.tick(now=now + 600)
    assert all(
        job["kind"] != "observability.journal-prune" for job in store.list_jobs()
    )
    assert store.finish(pinned, "succeeded")
    complete(store.claim("backup"), now + 600)
    schedule.tick(now=now + 720)
    expired = [
        job for job in store.list_jobs() if job["kind"] == "observability.journal-prune"
    ]
    assert any(json.loads(job["input"])["artifactId"] == first["id"] for job in expired)
    with pytest.raises(DomainError, match="expired"):
        backups.restore(admin, zone.id, "recovery", first["id"], "after-retention")
    store.save_host("vps_3", status="detached")
    assert not schedule.configure(admin, zone.id, "primary", target, False)["enabled"]


@pytest.mark.parametrize("version,allowed", [(5, False), (6, True)])
def test_single_site_backup_requires_a_persistent_journal(store, version, allowed):
    with store.engine.begin() as connection:
        connection.execute(
            insert(hosts).values(
                id="vps_backup",
                name="backup",
                mesh_ip="10.77.0.3",
                status="ready",
            )
        )
    repo = ZoneRepository(store)
    zone = ObservabilityZone(
        id="obs_single",
        name="Single site",
        primary=ZonePlacement(vpsId="vps_one", failureDomain="dc-a"),
        status="pending",
        createdAt=datetime.now(UTC),
    )
    repo.create(zone, {"primary": store.host("vps_one")})
    deployment = store.claim("deployment")
    assert store.finish(deployment, "succeeded", {"bundleVersion": version})
    backups = JournalBackups(repo)
    admin = Principal("test", True)
    target = ZonePlacement(vpsId="vps_backup", failureDomain="dc-b")
    if not allowed:
        with pytest.raises(DomainError, match="not deployed"):
            backups.backup(admin, zone.id, "primary", target, "single")
        return
    operation = backups.backup(admin, zone.id, "primary", target, "single")
    job = store.get_job(operation["operationId"])
    assert job["kind"] == "observability.journal-backup"
    assert json.loads(job["input"])["target"]["vpsId"] == target.vpsId
    with pytest.raises(DomainError, match="independent"):
        backups.backup(
            admin,
            zone.id,
            "primary",
            ZonePlacement(vpsId="vps_backup", failureDomain="dc-a"),
            "same-dc",
        )
