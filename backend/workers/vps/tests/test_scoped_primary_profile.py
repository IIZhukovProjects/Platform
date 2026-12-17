import json
from types import SimpleNamespace

import pytest

from platform_backend.common.errors import DomainError
from platform_backend.modules.observability.zones import project_export_settings
from platform_vps_worker.observability_bundle import render_bundle
from platform_vps_worker.observability_host import scoped_sidecars
from platform_vps_worker.observability_profile import CollectorProfile

ZONE = "obs_" + "1" * 32
PRIMARY, RECOVERY = ("vps_" + v * 32 for v in ("1", "2"))
PROFILE = CollectorProfile(ZONE, PRIMARY, ())
JOURNAL = ["http://10.1.1.1:30001", "http://10.1.1.2:30002"]
DIRECT = ("http://10.1.1.1:45001", "http://10.1.1.2:45002")


def render(**overrides):
    args = dict(
        peer=("10.1.1.2", 30002),
        host_id=PRIMARY,
        ingestion_mode="available-site",
        endpoints=JOURNAL,
        collector_profile=PROFILE,
        direct_metrics=DIRECT,
    )
    args.update(overrides)
    return render_bundle("10.1.1.1", 19001, "fixture", 30001, "ab" * 32, **args)


def test_embedded_profile_preserves_queues_and_routes():
    orig = json.loads(
        render(collector_profile=None, direct_metrics=())["collector.json"]
    )
    prepared = json.loads(render(direct_metrics=())["collector.json"])
    assert prepared["receivers"]["hostmetrics"]["collection_interval"] == "60s"
    assert prepared["processors"]["batch"]["timeout"] == "10s"
    assert prepared["exporters"] == orig["exporters"]
    direct = json.loads(render()["collector.json"])
    assert direct["service"]["pipelines"] == orig["service"]["pipelines"]
    assert direct["exporters"]["otlphttp"] == orig["exporters"]["otlphttp"]
    for index, name in enumerate(("otlphttp/ha_primary", "otlphttp/ha_recovery")):
        exporter = direct["exporters"][name]
        assert exporter["endpoint"] == JOURNAL[index]
        assert exporter["metrics_endpoint"] == DIRECT[index] + "/v1/metrics"
        assert exporter["sending_queue"] == orig["exporters"][name]["sending_queue"]
    assert direct["extensions"]["file_storage"]["directory"] == "/queue"


@pytest.mark.parametrize(
    "changes",
    [
        {"ingestion_mode": "two-receipt"},
        {"collector_profile": None},
        {"host_id": RECOVERY},
        {"host_id": None},
        {"endpoints": ()},
        {"resource_profile": "recovery"},
        {"direct_metrics": DIRECT[:1]},
    ],
)
def test_bad_direct_profile(changes):
    with pytest.raises(ValueError):
        render(**changes)


def test_separate_embedded_and_standalone_bindings():
    sites = [
        dict(site=role, host_id=host, id=n, zone_id=ZONE, mesh_ip=f"10.1.1.{n}")
        for n, (role, host) in enumerate(
            [("primary", PRIMARY), ("recovery", RECOVERY)], 1
        )
    ]
    store = SimpleNamespace(
        host=lambda k: dict(
            status="ready",
            mesh_ip=next(s["mesh_ip"] for s in sites if s["host_id"] == k),
        )
    )
    assert (
        scoped_sidecars(store, ZONE, PRIMARY, sites, JOURNAL, embedded_primary=True)
        == DIRECT
    )
    assert scoped_sidecars(store, ZONE, RECOVERY, sites, JOURNAL) == DIRECT
    with pytest.raises(DomainError):
        scoped_sidecars(store, ZONE, RECOVERY, sites, JOURNAL, embedded_primary=True)
    with pytest.raises(DomainError):
        scoped_sidecars(
            store, ZONE, PRIMARY, sites, list(reversed(JOURNAL)), embedded_primary=True
        )


def test_sdk_timing_is_explicit(monkeypatch):
    project = "prj_" + "a" * 32
    monkeypatch.delenv("PLATFORM_OTEL_BATCH_PROJECTS", raising=False)
    assert project_export_settings(project) == {}
    monkeypatch.setenv("PLATFORM_OTEL_BATCH_PROJECTS", "*,other," + project)
    assert not project_export_settings("prj_" + "b" * 32)
    assert not project_export_settings("other")
    env = project_export_settings(project)
    assert env["OTEL_METRIC_EXPORT_INTERVAL"] == "60000"
    assert env["OTEL_BSP_SCHEDULE_DELAY"] == env["OTEL_BLRP_SCHEDULE_DELAY"] == "10000"
    assert not any("SAMPLER" in key for key in env)


def test_explicit_direct_rollback_keeps_synced_queues():
    collector = json.loads(
        render(primary_pilot=True, direct_metrics=())["collector.json"]
    )
    assert collector["extensions"]["file_storage"]["fsync"] is True
    assert collector["receivers"]["hostmetrics"]["collection_interval"] == "60s"
    assert all("metrics_endpoint" not in e for e in collector["exporters"].values())
