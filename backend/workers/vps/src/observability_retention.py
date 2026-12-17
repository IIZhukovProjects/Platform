"""Generate tenant-only retention candidates for offline validation, never install them.

Pass the files returned by render_bundle and a fresh ProjectRepository.all("projects",
observability_zone_id=zone_id) snapshot. The caller must provide both an explicit
selection and the protected-project inventory. No deployment path calls this module.

Before integration, validate each candidate on the exact image with throwaway
storage and synthetic tenants. Mount runtimeJson under runtimeFile using bindMount
and add configAddition to the named configFile, without replacing existing limits.
Check effective settings and compaction for selected, unselected and infrastructure
tenants, including inherited HA, ingestion and relabel settings. Repeat on each site.
Changing a real backend's retention can cause permanent deletes on compaction.
"""

import json
import re

from platform_backend.modules.observability.otlp_gateway import (
    INFRASTRUCTURE_SCOPE,
    tenant_id,
)

# Review config format and defaults again before changing any image.
_TARGETS = {
    "mimir": (
        "grafana/mimir:3.2.2",
        "/etc/mimir/platform.yaml",
        "/etc/mimir/retention.json",
    ),
    "loki": (
        "grafana/loki:3.7.0",
        "/etc/loki/platform.yaml",
        "/etc/loki/retention.json",
    ),
    "tempo": ("grafana/tempo:2.9.0", "/etc/tempo.yaml", "/etc/tempo-retention.json"),
}


def _ids(values):
    if (
        not isinstance(values, (tuple, list, set, frozenset))
        or any(
            not isinstance(value, str) or not re.fullmatch("prj_[0-9a-f]{32}", value)
            for value in values
        )
        or len(values) != len(set(values))
    ):
        raise ValueError("Expected distinct explicit project IDs")
    return set(values)


def _selection(project_ids, zone_projects, protected_project_ids):
    selected, protected = _ids(project_ids), _ids(protected_project_ids)
    by_id = {}
    seen_tenants = {tenant_id(INFRASTRUCTURE_SCOPE)}
    for project in zone_projects:
        if project.id in by_id:
            raise ValueError("Duplicate project in zone snapshot")
        tenant = tenant_id(project.id)
        if tenant in seen_tenants:
            raise ValueError("Ambiguous tenant ownership")
        seen_tenants.add(tenant)
        by_id[project.id] = tenant
        if (
            not project.slug
            or not project.name
            or re.search(
                "vpn|wireguard|audit|аудит",
                project.slug + " " + project.name,
                re.IGNORECASE,
            )
        ):
            protected.add(project.id)
    if not selected <= by_id.keys() or selected & protected:
        raise ValueError("Unknown or protected retention scope")
    return {project: by_id[project] for project in sorted(selected)}


def _check_baseline(backend, config):
    if {"runtime_config", "overrides", "per_tenant_override_config"} & config.keys():
        raise ValueError("Existing runtime policy requires separate review")
    if backend == "loki":
        schemas = config["schema_config"]["configs"]
        valid = (
            config["auth_enabled"] is True
            and config["limits_config"] == {"retention_period": "336h"}
            and config["compactor"]["retention_enabled"] is True
            and config["compactor"]["delete_request_store"] == "filesystem"
            and len(schemas) == 1
            and schemas[0]["store"] == "tsdb"
            and schemas[0]["schema"] == "v13"
            and schemas[0]["index"]["period"] == "24h"
        )
    elif backend == "mimir":
        valid = (
            config["multitenancy_enabled"] is True
            and config["limits"]["compactor_blocks_retention_period"] == "720h"
            and config["limits"].get("name_validation_scheme", "legacy") == "legacy"
            and config["limits"].get("otel_metric_suffixes_enabled", False) is False
        )
    else:
        valid = (
            config["multitenancy_enabled"] is True
            and config["compactor"]["compaction"]["block_retention"] == "168h"
        )
    if not valid:
        raise ValueError("Unexpected tenancy, compaction or retention baseline")


def retention_plan(
    bundle, *, zone_id, project_ids, zone_projects, protected_project_ids
):
    """Return a dry-run diff only. Never copy credentials or other bundle data into it."""
    if not isinstance(zone_id, str) or not re.fullmatch("obs_[0-9a-f]{32}", zone_id):
        raise ValueError("Expected one observability zone")
    owners = _selection(project_ids, zone_projects, protected_project_ids)
    result = {"dryRun": True, "zoneId": zone_id, "tenants": owners, "backends": {}}
    if not owners:
        return result

    # Per-tenant limits only. No wildcard, default override, global compactor
    # change, shorter query lookback, Prometheus flag or journal expiry.
    limits = {
        # Mimir 3.2.2 reports "" and null in /runtime_config?mode=diff if
        # these two defaults are omitted from an otherwise sparse override.
        # Pin the tested baseline; never change metric naming as a side effect.
        "mimir": {
            "compactor_blocks_retention_period": "336h",
            "name_validation_scheme": "legacy",
            "otel_metric_suffixes_enabled": False,
        },
        "loki": {"retention_period": "168h"},
        # Tempo 2.9.0 replaces the whole per-tenant limits object. A sparse
        # entry zeros the ingestion, read and trace-size limits. Preserve
        # all effective fields from /status/runtime_config > defaults.
        "tempo": {
            "compaction": {"block_retention": "72h"},
            "ingestion": {
                "rate_strategy": "local",
                "rate_limit_bytes": 15_000_000,
                "burst_size_bytes": 20_000_000,
                "max_traces_per_user": 10_000,
            },
            "read": {"max_bytes_per_tag_values_query": 1_000_000},
            "metrics_generator": {
                "generate_native_histograms": "classic",
                "ingestion_time_range_slack": "0s",
                "native_histogram_bucket_factor": 1.1,
                "native_histogram_max_bucket_number": 100,
                "native_histogram_min_reset_duration": "15m0s",
            },
            "global": {"max_bytes_per_trace": 5_000_000},
        },
    }
    try:
        services = json.loads(bundle["compose.json"])["services"]
        for backend, (image, static_path, runtime_path) in _TARGETS.items():
            service = services[backend]
            filename = backend + "-retention.json"
            static = backend + ".json"
            if (
                service["image"] != image
                or service["command"] != ["-config.file=" + static_path]
                or f"./{static}:{static_path}:ro" not in service["volumes"]
                or filename in bundle
                or any(
                    runtime_path in mount or filename in mount
                    for mount in service["volumes"]
                )
            ):
                raise ValueError("Backend image, arguments or mounts changed")
            _check_baseline(backend, json.loads(bundle[static]))
            addition = (
                {"overrides": {"per_tenant_override_config": runtime_path}}
                if backend == "tempo"
                else {"runtime_config": {"file": runtime_path}}
            )
            runtime = {
                "overrides": {tenant: limits[backend] for tenant in owners.values()}
            }
            result["backends"][backend] = {
                "image": image,
                "configFile": static,
                "configAddition": addition,
                "runtimeFile": filename,
                "runtimeJson": json.dumps(runtime, sort_keys=True),
                "bindMount": f"./{filename}:{runtime_path}:ro",
            }
    except (AttributeError, IndexError, KeyError, TypeError, json.JSONDecodeError):
        raise ValueError("Invalid rendered observability bundle") from None
    return result
