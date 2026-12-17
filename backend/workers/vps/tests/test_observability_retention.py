"""Offline diff checks only. No backend or compactor is started."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from platform_backend.modules.observability.otlp_gateway import (
    INFRASTRUCTURE_SCOPE,
    tenant_id,
)
from platform_vps_worker import observability_retention as retention
from platform_vps_worker.observability_bundle import render_bundle

ZONE = "obs_" + "1" * 32
A, B, OTHER, VPN, PROTECTED = ["prj_" + digit * 32 for digit in "23456"]
PROJECTS = [
    SimpleNamespace(id=ident, name="Display", slug=slug)
    for ident, slug in [
        (A, "first"),
        (B, "second"),
        (OTHER, "third"),
        (VPN, "vpn"),
        (PROTECTED, "private"),
    ]
]


def files(site="primary"):
    return render_bundle(
        "10.77.0.4", 30001, "fixture-password", 31001, "ab" * 32, resource_profile=site
    )


def plan(bundle, ids=(B, A)):
    return retention.retention_plan(
        bundle,
        zone_id=ZONE,
        project_ids=ids,
        zone_projects=PROJECTS,
        protected_project_ids=[PROTECTED],
    )


@pytest.mark.parametrize("site", ["primary", "recovery"])
def test_scoped_dry_run_does_not_change_any_global_settings_or_echo_secrets(site):
    bundle = files(site)
    before = deepcopy(bundle)
    result = plan(bundle)
    assert result == plan(bundle, (A, B)) and bundle == before
    assert result["dryRun"] is True and result["zoneId"] == ZONE
    assert result["tenants"] == {p: tenant_id(p) for p in (A, B)}
    for hidden in [
        "fixture-password",
        "ab" * 32,
        *(tenant_id(p) for p in (OTHER, VPN, PROTECTED, INFRASTRUCTURE_SCOPE)),
    ]:
        assert hidden not in json.dumps(result)
    expected = {
        "mimir": (
            "grafana/mimir:3.2.2",
            {
                "compactor_blocks_retention_period": "336h",
                "name_validation_scheme": "legacy",
                "otel_metric_suffixes_enabled": False,
            },
        ),
        "loki": ("grafana/loki:3.7.0", {"retention_period": "168h"}),
        "tempo": (
            "grafana/tempo:2.9.0",
            {
                "compaction": {"block_retention": "72h"},
                "ingestion": {
                    "rate_strategy": "local",
                    "rate_limit_bytes": 15000000,
                    "burst_size_bytes": 20000000,
                    "max_traces_per_user": 10000,
                },
                "read": {"max_bytes_per_tag_values_query": 1000000},
                "metrics_generator": {
                    "generate_native_histograms": "classic",
                    "ingestion_time_range_slack": "0s",
                    "native_histogram_bucket_factor": 1.1,
                    "native_histogram_max_bucket_number": 100,
                    "native_histogram_min_reset_duration": "15m0s",
                },
                "global": {"max_bytes_per_trace": 5000000},
            },
        ),
    }
    assert set(result["backends"]) == set(expected)
    for name, patch in result["backends"].items():
        image, limit = expected[name]
        assert patch["image"] == image
        assert patch["configFile"] == name + ".json"
        assert not set(json.loads(before[patch["configFile"]])) & set(
            patch["configAddition"]
        )
        assert json.loads(patch["runtimeJson"]) == {
            "overrides": {tenant_id(p): limit for p in (A, B)}
        }
        source, target, mode = patch["bindMount"].split(":")
        assert source == "./" + patch["runtimeFile"] and mode == "ro"
        if name == "tempo":
            assert patch["configAddition"] == {
                "overrides": {"per_tenant_override_config": target}
            }
        else:
            assert patch["configAddition"] == {"runtime_config": {"file": target}}


def test_empty_is_noop():
    assert plan({}, ())["backends"] == {}


@pytest.mark.parametrize(
    "ids",
    [
        (A, A),
        (A, VPN),
        (PROTECTED,),
        (INFRASTRUCTURE_SCOPE,),
        ("*",),
        ("prj_" + "f" * 32,),
        (tenant_id(A),),
        A,
        None,
        [None],
    ],
)
def test_never_widen_or_silently_truncate_scope(ids):
    with pytest.raises(ValueError):
        plan({}, ids)


def test_tenant_collision_including_unselected_project_is_rejected(monkeypatch):
    monkeypatch.setattr(
        retention, "tenant_id", lambda ident: tenant_id(A if ident == OTHER else ident)
    )
    with pytest.raises(ValueError, match="Ambiguous"):
        plan({})


@pytest.mark.parametrize("name", ["mimir", "loki", "tempo"])
@pytest.mark.parametrize(
    "change", ["global", "tenancy", "runtime", "image", "mount", "file"]
)
def test_baseline_drift_is_an_error_not_an_overwrite(name, change):
    bundle = files()
    compose = json.loads(bundle["compose.json"])
    service = compose["services"][name]
    cfg = json.loads(bundle[name + ".json"])
    if change == "global":
        if name == "tempo":
            cfg["compactor"]["compaction"]["block_retention"] = "72h"
        elif name == "loki":
            cfg["limits_config"]["retention_period"] = "168h"
        else:
            cfg["limits"]["compactor_blocks_retention_period"] = "336h"
    elif change == "tenancy":
        cfg["auth_enabled" if name == "loki" else "multitenancy_enabled"] = False
    elif change == "runtime":
        cfg["overrides" if name == "tempo" else "runtime_config"] = {}
    elif change == "image":
        service["image"] = "different"
    elif change == "mount":
        service["volumes"].append("./" + name + "-retention.json:/etc/other:ro")
    elif change == "file":
        bundle[name + "-retention.json"] = "{}"
    bundle["compose.json"] = json.dumps(compose)
    bundle[name + ".json"] = json.dumps(cfg)
    before = deepcopy(bundle)
    with pytest.raises(ValueError):
        plan(bundle)
    assert before == bundle


@pytest.mark.parametrize(
    "change",
    [{"name_validation_scheme": "utf8"}, {"otel_metric_suffixes_enabled": True}],
)
def test_mimir_naming_defaults_must_match_tested_image(change):
    bundle = files()
    cfg = json.loads(bundle["mimir.json"])
    cfg["limits"].update(change)
    bundle["mimir.json"] = json.dumps(cfg)
    with pytest.raises(ValueError):
        plan(bundle)
