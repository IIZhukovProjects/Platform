"""Host telemetry collector, isolated from application project tenants."""

import json
from copy import deepcopy

from platform_backend.modules.observability.host_samples import (
    PERSISTENT_FILESYSTEM_TYPES,
)
from platform_backend.modules.observability.metrics_gateway import (
    DIRECT_HEADER,
    producer_proof,
)
from platform_backend.modules.observability.otlp_gateway import (
    COLLECTION_FANOUT_HEADER,
    COLLECTION_FANOUT_VALUE,
    issue_host_token,
)

from .observability_profile import (
    apply_host_profile,
)
from .observability_profile import (
    collector_policy as collector_policy,
)

IMAGE = "otel/opentelemetry-collector-contrib:0.142.0"
VOLUME = "volume-host-collector"
HOST_METRICS_INTERVAL = 30
HA_EXPORTERS = ("otlphttp/ha_primary", "otlphttp/ha_recovery")


def retain_metrics_queue(config):
    """Keep the original metrics queue live when ICMP owns new host samples."""
    config["receivers"]["nop/drain"] = {}
    config["service"]["pipelines"]["metrics/legacy_drain"] = {
        "receivers": ["nop/drain"],
        "exporters": ["otlphttp"],
    }


def fanout(config, endpoints, *, drain_metrics=False):
    """Drain the unchanged legacy queue; enqueue new samples independently."""
    if len(endpoints) != 2 or len(set(endpoints)) != 2:
        raise ValueError("Fanout requires two distinct sites")
    legacy = config["exporters"]["otlphttp"]
    config["receivers"]["nop/drain"] = {}
    pipelines = config["service"]["pipelines"]
    signals = set()
    for name, pipeline in list(pipelines.items()):
        if "otlphttp" not in pipeline["exporters"]:
            continue
        signals.add(name.split("/", 1)[0])
        pipeline["exporters"] = [
            value for value in pipeline["exporters"] if value != "otlphttp"
        ]
        pipeline["exporters"] += HA_EXPORTERS
    # Never mark historical requests as independently queued in two sites.
    # nop is a bundled receiver in the pinned collector; it creates no input.
    for signal in signals:
        pipelines[signal + "/legacy_drain"] = {
            "receivers": ["nop/drain"],
            "exporters": ["otlphttp"],
        }
    if drain_metrics:
        retain_metrics_queue(config)
        pipelines["metrics/independent_drain"] = {
            "receivers": ["nop/drain"],
            "exporters": list(HA_EXPORTERS),
        }
    for name, endpoint in zip(HA_EXPORTERS, endpoints, strict=True):
        exporter = deepcopy(legacy)
        exporter["endpoint"] = endpoint
        exporter["headers"][COLLECTION_FANOUT_HEADER] = COLLECTION_FANOUT_VALUE
        config["exporters"][name] = exporter


def metrics_pilot(config, key, host_id, interval_seconds, direct_endpoints=()):
    """Adopt the existing host-only writer pair without moving any queue IDs."""
    if "hostmetrics" in config["receivers"]:
        config["receivers"]["hostmetrics"]["collection_interval"] = (
            f"{interval_seconds}s"
        )
    config["extensions"]["file_storage"]["fsync"] = True
    if not direct_endpoints:
        return
    expected = "Bearer " + issue_host_token(bytes.fromhex(key), host_id)
    proof = producer_proof(bytes.fromhex(key), host_id)
    branches = [config["exporters"][name] for name in HA_EXPORTERS]
    pipelines = config["service"]["pipelines"]
    receivers = pipelines.get("metrics", {}).get("receivers", [])
    direct_pipeline = "metrics" if receivers else "metrics/independent_drain"
    writers = pipelines[direct_pipeline]["exporters"]
    if (
        receivers not in ([], ["hostmetrics"])
        or tuple(writers) != HA_EXPORTERS
        or any(
            set(pipeline["exporters"]).intersection(HA_EXPORTERS)
            for name, pipeline in pipelines.items()
            if name != direct_pipeline and not name.startswith("logs")
        )
    ):
        raise ValueError(
            "Direct endpoints require only the dedicated infrastructure metrics pipeline"
        )
    for branch in branches:
        if (
            branch["sending_queue"].get("storage") != "file_storage"
            or branch["headers"].get("Authorization") != expected
            or branch["headers"].get(COLLECTION_FANOUT_HEADER)
            != COLLECTION_FANOUT_VALUE
        ):
            raise ValueError(
                "Direct metrics require the existing authenticated persistent queues"
            )
    # OTel keys queue storage by component ID and signal. Keep legacy queues,
    # the journal endpoint for logs, and the per-site exporter names unchanged.
    for branch, endpoint in zip(branches, direct_endpoints, strict=True):
        branch["metrics_endpoint"] = endpoint + "/v1/metrics"
        branch["headers"][DIRECT_HEADER] = proof


def render_collector(
    key,
    host_id,
    address,
    otlp_port,
    health_port,
    *,
    workloads=(),
    platform_project=None,
    platform_labels=None,
    pull=False,
    collector_profile=None,
):
    config = {
        "extensions": {
            "health_check": {"endpoint": f"{address}:{health_port}"},
            "file_storage": {"directory": "/queue", "create_directory": True},
        },
        "receivers": {
            "hostmetrics": {
                "root_path": "/hostfs",
                "collection_interval": f"{HOST_METRICS_INTERVAL}s",
                "scrapers": {
                    name: {}
                    if name != "filesystem"
                    else {
                        "include_fs_types": {
                            "fs_types": list(PERSISTENT_FILESYSTEM_TYPES),
                            "match_type": "strict",
                        },
                    }
                    for name in (
                        "cpu",
                        "memory",
                        "filesystem",
                        "load",
                        "network",
                        "disk",
                    )
                },
            },
            "journald": {
                "root_path": "/hostfs",
                "journalctl_path": "/usr/bin/journalctl",
                "storage": "file_storage",
                "start_at": "beginning",
            },
            "filelog/docker": {
                "include": ["/hostfs/var/lib/docker/containers/*/*-json.log"],
                "include_file_path": True,
                "storage": "file_storage",
                "start_at": "beginning",
                "operators": [
                    {
                        "type": "json_parser",
                        "timestamp": {
                            "parse_from": "attributes.time",
                            "layout_type": "gotime",
                            "layout": "2006-01-02T15:04:05.999999999Z07:00",
                        },
                    },
                    {"type": "move", "from": "attributes.log", "to": "body"},
                ],
            },
        },
        "processors": {
            "memory_limiter": {
                "check_interval": "1s",
                "limit_mib": 192,
                "spike_limit_mib": 32,
            },
            "resource": {
                "attributes": [
                    {
                        "key": "service.name",
                        "value": "platform-vps",
                        "action": "upsert",
                    },
                    {"key": "platform.vps.id", "value": host_id, "action": "upsert"},
                    {
                        "key": "service.instance.id",
                        "value": host_id,
                        "action": "upsert",
                    },
                ]
            },
            "batch": {
                "send_batch_size": 128,
                "send_batch_max_size": 128,
                "timeout": "5s",
            },
            "filter/host_metrics": {
                "error_mode": "ignore",
                "metrics": {
                    "metric": [
                        'not IsMatch(name, "^system[.](cpu[.](time|load_average[.].*)|memory[.]usage|filesystem[.](usage|inodes[.]usage)|network[.](io|errors|dropped)|disk[.](io|operation_time|operations|io_time))$")'
                    ],
                    "datapoint": [
                        'IsMatch(metric.name, "^system[.]network[.]") and IsMatch(attributes["device"], "^(lo|docker.*|veth.*|br-.*)$")',
                        'IsMatch(metric.name, "^system[.]disk[.]") and IsMatch(attributes["device"], "^(loop.*|ram.*|zram.*)$")',
                    ],
                },
            },
        },
        "exporters": {
            "otlphttp": {
                "endpoint": f"http://{address}:{otlp_port}",
                "headers": {
                    "Authorization": "Bearer "
                    + issue_host_token(bytes.fromhex(key), host_id)
                },
                "timeout": "10s",
                "retry_on_failure": {
                    "initial_interval": "1s",
                    "max_interval": "30s",
                    "max_elapsed_time": "0s",
                },
                "sending_queue": {
                    "storage": "file_storage",
                    "queue_size": 1000,
                    "num_consumers": 2,
                },
            },
        },
        "service": {
            "extensions": ["health_check", "file_storage"],
            "pipelines": {
                "metrics": {
                    "receivers": ["hostmetrics"],
                    "processors": [
                        "memory_limiter",
                        "filter/host_metrics",
                        "resource",
                        "batch",
                    ],
                    "exporters": ["otlphttp"],
                },
                "logs": {
                    "receivers": ["journald", "filelog/docker"],
                    "processors": ["memory_limiter", "resource", "batch"],
                    "exporters": ["otlphttp"],
                },
            },
        },
    }
    if pull or workloads or platform_project:
        statements = []
        for item in workloads:
            match = (
                'IsMatch(attributes["container.name"], '
                + json.dumps("^/?platform-" + item["instanceId"] + "$")
                + ")"
            )
            for key, value in item["labels"].items():
                resource_key = (
                    key.replace("platform_", "platform.", 1).replace("_id", ".id")
                    if key.startswith("platform_")
                    else key
                )
                if key == "service_name":
                    resource_key = "service.name"
                statements.append(
                    f"set(attributes[{json.dumps(resource_key)}], {json.dumps(value)}) where {match}"
                )
        if platform_project:
            match = 'IsMatch(attributes["container.name"], "^/?(pd-)?ctl-.*")'
            statements.extend(
                [
                    'set(attributes["platform.project.id"], '
                    + json.dumps(platform_project)
                    + ") where "
                    + match,
                    'set(attributes["service.name"], attributes["container.name"]) where '
                    + match,
                ]
            )
            for label, value in (platform_labels or {}).items():
                resource_key = (
                    label.replace("platform_", "platform.", 1).replace("_id", ".id")
                    if label.startswith("platform_")
                    else label
                )
                statements.append(
                    f"set(attributes[{json.dumps(resource_key)}], {json.dumps(value)}) where {match}"
                )
            statements.extend(
                [
                    'replace_pattern(attributes["service.name"], "^/?(pd-)?ctl-[^-]+-", "") where '
                    + match,
                    'replace_pattern(attributes["service.name"], "-[0-9]+$", "") where '
                    + match,
                    'set(attributes["service.name"], Concat(["platform", attributes["service.name"]], "-")) where '
                    + match,
                ]
            )
        config["receivers"]["docker_stats"] = {
            "endpoint": "unix:///var/run/docker.sock",
            "collection_interval": "30s",
            "timeout": "10s",
            "api_version": "1.44",
            "metrics": {
                name: {"enabled": True}
                for name in (
                    "container.cpu.throttling_data.periods",
                    "container.cpu.throttling_data.throttled_periods",
                    "container.cpu.throttling_data.throttled_time",
                )
            },
        }
        config["processors"]["filter/container_metrics"] = {
            "error_mode": "propagate",
            "metrics": {
                "metric": [
                    'not IsMatch(name, "^container[.](cpu[.](usage[.]total|throttling_data[.](throttled_time|throttled_periods|periods))|memory[.](usage[.](total|limit)|percent|cache)|network[.]io[.](usage[.](rx_bytes|tx_bytes)|errors[.](rx|tx)|dropped[.](rx|tx))|restarts)$")'
                ]
            },
        }
        config["processors"]["transform/workloads"] = {
            "error_mode": "propagate",
            "metric_statements": [{"context": "resource", "statements": statements}],
        }
        config["exporters"]["prometheus"] = {
            "endpoint": f"{address}:19464",
            "translation_strategy": "UnderscoreEscapingWithoutSuffixes",
            "resource_to_telemetry_conversion": {"enabled": True},
            "without_scope_info": True,
            "metric_expiration": "90s",
        }
        config["service"]["pipelines"]["metrics"]["exporters"].append("prometheus")
        config["service"]["pipelines"]["metrics/containers"] = {
            "receivers": ["docker_stats"],
            "processors": [
                "memory_limiter",
                "filter/container_metrics",
                "resource",
                "transform/workloads",
                "batch",
            ],
            "exporters": ["prometheus"],
        }
    if collector_profile is not None:
        apply_host_profile(config, collector_profile, host_id)
    service = {
        "image": IMAGE,
        "command": ["--config=/etc/otelcol/platform.yaml"],
        "user": "0:999",
        "network_mode": "host",
        "volumes": [
            "./collector.json:/etc/otelcol/platform.yaml:ro",
            f"./{VOLUME}:/queue",
            "/:/hostfs:ro,rslave",
            *(
                ["/var/run/docker.sock:/var/run/docker.sock:ro"]
                if pull or workloads or platform_project
                else []
            ),
        ],
        "cap_drop": ["ALL"],
        "cap_add": ["SYS_CHROOT", "DAC_READ_SEARCH"],
        "read_only": True,
        "mem_limit": "256m",
        "pids_limit": 64,
        # The filelog receiver reads Docker JSON logs. Keep collector diagnostics
        # accessible through Docker without feeding its retry logs back into itself.
        "logging": {"driver": "local"},
        "security_opt": ["no-new-privileges:true"],
        "restart": "unless-stopped",
    }
    return service, json.dumps(config)
