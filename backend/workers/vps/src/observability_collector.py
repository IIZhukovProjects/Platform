"""Host telemetry collector, isolated from application project tenants."""

import json

from platform_backend.modules.observability.otlp_gateway import issue_host_token

IMAGE = "otel/opentelemetry-collector-contrib:0.142.0"
VOLUME = "volume-host-collector"


def render_collector(key, host_id, address, otlp_port, health_port):
    config = {
        "extensions": {
            "health_check": {"endpoint": f"{address}:{health_port}"},
            "file_storage": {"directory": "/queue", "create_directory": True},
        },
        "receivers": {
            "hostmetrics": {
                "root_path": "/hostfs",
                "collection_interval": "30s",
                "scrapers": {
                    name: {}
                    for name in (
                        "cpu",
                        "memory",
                        "filesystem",
                    )
                },
            },
            "journald": {
                "root_path": "/hostfs",
                "journalctl_path": "/usr/bin/journalctl",
                "storage": "file_storage",
                "start_at": "end",
            },
            "filelog/docker": {
                "include": ["/hostfs/var/lib/docker/containers/*/*-json.log"],
                "include_file_path": True,
                "storage": "file_storage",
                "start_at": "end",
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
                        'name != "system.cpu.time" and name != "system.memory.usage" and name != "system.filesystem.usage"'
                    ],
                    "datapoint": [
                        'metric.name == "system.cpu.time" and attributes["state"] != "idle"',
                        'metric.name == "system.filesystem.usage" and (attributes["mountpoint"] != "/" or attributes["state"] != "used")',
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
                    "processors": ["memory_limiter", "filter/host_metrics", "resource", "batch"],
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
    service = {
        "image": IMAGE,
        "command": ["--config=/etc/otelcol/platform.yaml"],
        "user": "0:999",
        "network_mode": "host",
        "volumes": [
            "./collector.json:/etc/otelcol/platform.yaml:ro",
            f"./{VOLUME}:/queue",
            "/:/hostfs:ro,rslave",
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
