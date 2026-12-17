"""Render zone backends, private gateways and host collection."""

import json
import os
import re
import stat
from pathlib import Path

from platform_backend.modules.observability import otlp_gateway, otlp_journal

VOLUMES = (
    "volume-grafana",
    "volume-prometheus",
    "volume-loki",
    "volume-tempo",
    "volume-mimir",
)
SERVICES = frozenset(
    {"grafana", "prometheus", "loki", "tempo", "mimir", "otlp", "readiness"}
)


JOURNAL_VOLUME = "volume-otlp-journal"
SERVICE_MEMORY = {
    "grafana": 384,
    "prometheus": 192,
    "loki": 512,
    "tempo": 2048,
    "mimir": 640,
}
RECOVERY_MEMORY = {
    **SERVICE_MEMORY,
    "grafana": 384,
    "prometheus": 320,
    "tempo": 1536,
    "mimir": 768,
}
# Keep the prior Go limits to leave more room for the SQLite, TSDB and Tempo file caches.
RECOVERY_GO_MEMORY = {"grafana": 153, "prometheus": 102, "tempo": 768}


def _unique_pairs(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate journal policy key")
    return values


def journal_policy(state_dir, zone, site, host):
    """Only opt in one exact placement. The agent refuses implicit downgrades."""
    if not (
        re.fullmatch(r"obs_[a-f0-9]{32}", zone)
        and site in ("primary", "recovery")
        and re.fullmatch(r"vps_[a-f0-9]{32}", host)
    ):
        return None
    path = Path(state_dir) / f"observability-journal-{zone}-{site}-{host}.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
            or not 0 < info.st_size <= 4096
        ):
            raise ValueError("Invalid journal policy file")
        policy = json.loads(stream.read(4097), object_pairs_hook=_unique_pairs)
    if (
        not isinstance(policy, dict)
        or set(policy) != {"zoneId", "site", "vpsId", "limitsMiB"}
        or (policy["zoneId"], policy["site"], policy["vpsId"]) != (zone, site, host)
    ):
        raise ValueError("Journal policy does not match the placement")
    return otlp_journal.validate_signal_limits(policy["limitsMiB"])


def render_bundle(
    address,
    port,
    password,
    otlp_port,
    key,
    *,
    peer=None,
    host_id=None,
    grafana_url=None,
    ingestion_mode="two-receipt",
    endpoints=(),
    resource_profile="primary",
    signal_limits=None,
    collector_profile=None,
    direct_metrics=(),
    primary_pilot=False,
):
    if resource_profile not in ("primary", "recovery"):
        raise ValueError("Unknown observability resource profile")

    def mounted(name, path):
        return f"./{name}:{path}:ro"

    infrastructure_tenant = otlp_gateway.tenant_id(otlp_gateway.INFRASTRUCTURE_SCOPE)
    services = {
        "grafana": {
            "image": "grafana/grafana:12.1.1",
            "environment": {
                "GF_SECURITY_ADMIN_PASSWORD": password,
                "GF_USERS_ALLOW_SIGN_UP": "false",
                "GF_AUTH_ANONYMOUS_ENABLED": "false",
                "GF_DATABASE_WAL": "true",
                "GF_DATABASE_QUERY_RETRIES": "10",
                "GF_ANALYTICS_REPORTING_ENABLED": "false",
                "GF_ANALYTICS_CHECK_FOR_UPDATES": "false",
                "GF_NEWS_NEWS_FEED_ENABLED": "false",
                "GF_ANALYTICS_FEEDBACK_LINKS_ENABLED": "false",
            },
            "ports": [{"target": 3000, "published": str(port), "host_ip": address}],
            "volumes": [
                "./volume-grafana:/var/lib/grafana",
                mounted(
                    "grafana.json",
                    "/etc/grafana/provisioning/datasources/platform.yaml",
                ),
            ],
        },
        "prometheus": {
            "image": "prom/prometheus:v3.5.0",
            "command": [
                "--config.file=/etc/prometheus/prometheus.yml",
                "--storage.tsdb.path=/prometheus",
                "--storage.tsdb.retention.time=30d",
            ],
            "volumes": [
                "./volume-prometheus:/prometheus",
                mounted("prometheus.json", "/etc/prometheus/prometheus.yml"),
            ],
        },
        "loki": {
            "image": "grafana/loki:3.7.0",
            "command": ["-config.file=/etc/loki/platform.yaml"],
            "volumes": [
                "./volume-loki:/loki",
                mounted("loki.json", "/etc/loki/platform.yaml"),
            ],
        },
        "tempo": {
            "image": "grafana/tempo:2.9.0",
            "command": ["-config.file=/etc/tempo.yaml"],
            "volumes": [
                "./volume-tempo:/var/tempo",
                mounted("tempo.json", "/etc/tempo.yaml"),
            ],
        },
        "mimir": {
            "image": "grafana/mimir:3.2.2",
            "working_dir": "/mimir",
            "command": ["-config.file=/etc/mimir/platform.yaml"],
            "volumes": [
                "./volume-mimir:/mimir",
                mounted("mimir.json", "/etc/mimir/platform.yaml"),
            ],
        },
        "otlp": {
            "image": "python:3.12-alpine",
            "command": ["python", "-B", "/gateway.py"],
            "ports": [
                {"target": 4318, "published": str(otlp_port), "host_ip": address}
            ],
            "environment": {
                "SIGNING_KEY_FILE": "/signing-key",
                "OTLP_JOURNAL_PATH": "/journal/receipts.sqlite",
                "INGESTION_MODE": ingestion_mode,
                "SQLITE_TMPDIR": "/tmp",
            },
            "volumes": [
                mounted("gateway.py", "/gateway.py"),
                mounted("otlp_journal.py", "/otlp_journal.py"),
                mounted("signing-key", "/signing-key"),
                f"./{JOURNAL_VOLUME}:/journal",
            ],
            "read_only": True,
            # SQLite may spill statement journals during batched appends.
            "tmpfs": ["/tmp:size=32m,mode=1777,noexec,nosuid,nodev"],
            "pids_limit": 64,
            "mem_limit": "384m",
        },
        "readiness": {
            "image": "busybox:1.37.0",
            "command": ["sleep", "infinity"],
            "healthcheck": {
                "test": [
                    "CMD-SHELL",
                    (
                        "wget -q -O /dev/null http://grafana:3000/api/health && "
                        "wget -q -O /dev/null http://prometheus:9090/-/ready && "
                        "wget -q -O /dev/null http://loki:3100/ready && "
                        "wget -q -O /dev/null http://tempo:3200/ready && "
                        "wget -q -O /dev/null http://mimir:9009/ready && "
                        "wget -q -O /dev/null http://otlp:4318/readyz"
                    ),
                ],
                "interval": "5s",
                "timeout": "4s",
                "retries": 12,
            },
        },
    }
    if peer is not None:
        gateway = services["otlp"]
        gateway["environment"].update(
            REPLICA_HOST=peer[0],
            REPLICA_PORT=str(peer[1]),
            OTLP_JOURNAL_PATH="/journal/receipts.sqlite",
        )
    if signal_limits is not None:
        if (
            ingestion_mode != "available-site"
            or peer is None
            or len(set(endpoints)) != 2
            or len(endpoints) != 2
        ):
            raise ValueError("Signal journals require an applied available-site pair")
        limits = otlp_journal.validate_signal_limits(signal_limits)
        services["otlp"]["environment"]["OTLP_JOURNAL_SIGNAL_LIMITS"] = json.dumps(
            limits, sort_keys=True
        )
        memory = 3072 if resource_profile == "primary" else 2304
        services["otlp"].update(
            mem_limit=f"{memory}m", memswap_limit=f"{memory + 384}m"
        )
    for name, service in services.items():
        service["restart"] = "unless-stopped"
        # The agent installs bundle files as UID 999 with mode 0600.
        service["user"] = "999:999"
        service["security_opt"] = ["no-new-privileges:true"]
        service["cap_drop"] = ["ALL"]
        service["logging"] = {"driver": "local"}
        if name in SERVICE_MEMORY:
            memory = (
                RECOVERY_MEMORY if resource_profile == "recovery" else SERVICE_MEMORY
            )[name]
            service["mem_limit"] = f"{memory}m"
            soft_limit = memory * 3 // 4 if name == "tempo" else memory * 4 // 5
            if resource_profile == "recovery":
                soft_limit = RECOVERY_GO_MEMORY.get(name, soft_limit)
            service.setdefault("environment", {})["GOMEMLIMIT"] = f"{soft_limit}MiB"
    if resource_profile == "recovery":
        services["readiness"]["mem_limit"] = "32m"
    if (direct_metrics or primary_pilot) and (
        resource_profile != "primary"
        or ingestion_mode != "available-site"
        or not host_id
        or not collector_profile
        or len(endpoints) != 2
        or not peer
        or direct_metrics
        and (len(direct_metrics) != 2 or len(set(direct_metrics)) != 2)
    ):
        raise ValueError(
            "Direct host metrics require a scoped primary and both receivers"
        )
    collector_config = None
    if host_id is not None:
        from .observability_collector import render_collector

        services["host-collector"], collector_config = render_collector(
            key,
            host_id,
            address,
            otlp_port,
            port + 22000,
            collector_profile=collector_profile,
        )
        if endpoints:
            from .observability_collector import fanout

            # The local producer owns two persistent queues. On force-recreate,
            # start it after the replacement available-site gateway, so it
            # cannot send a fanout marker to the previous strict gateway.
            services["host-collector"]["depends_on"] = {
                "otlp": {"condition": "service_started"}
            }
            settings = json.loads(collector_config)
            fanout(settings, endpoints)
            if direct_metrics or primary_pilot:
                from .observability_collector import metrics_pilot
                from .observability_profile import INTERVAL

                metrics_pilot(settings, key, host_id, INTERVAL, direct_metrics)
            collector_config = json.dumps(settings)
        services["readiness"]["healthcheck"]["test"][1] += (
            f" && wget -q -O /dev/null http://{address}:{port + 22000}/"
        )
    configs = {
        "compose.json": {"services": services},
        "grafana.json": {
            "apiVersion": 1,
            "datasources": [
                {
                    "name": "Prometheus",
                    "type": "prometheus",
                    "uid": "prometheus",
                    "url": "http://prometheus:9090",
                    "isDefault": True,
                },
                {
                    "name": "VPS metrics",
                    "type": "prometheus",
                    "uid": "infrastructure-mimir",
                    "url": "http://mimir:9009/prometheus",
                    "jsonData": {"httpHeaderName1": "X-Scope-OrgID"},
                    "secureJsonData": {"httpHeaderValue1": infrastructure_tenant},
                },
                {
                    "name": "Loki",
                    "type": "loki",
                    "uid": "loki",
                    "url": "http://loki:3100",
                    "jsonData": {"httpHeaderName1": "X-Scope-OrgID"},
                    "secureJsonData": {"httpHeaderValue1": infrastructure_tenant},
                },
                {
                    "name": "Tempo",
                    "type": "tempo",
                    "uid": "tempo",
                    "url": "http://tempo:3200",
                    "jsonData": {"httpHeaderName1": "X-Scope-OrgID"},
                    "secureJsonData": {"httpHeaderValue1": infrastructure_tenant},
                },
            ],
        },
        "prometheus.json": {
            "global": {"scrape_interval": "60s"},
            "remote_write": [
                {
                    "url": "http://mimir:9009/api/v1/push",
                    "headers": {"X-Scope-OrgID": infrastructure_tenant},
                }
            ],
            "scrape_configs": [
                {
                    "job_name": service,
                    "static_configs": [{"targets": [target]}],
                    "metric_relabel_configs": [
                        {
                            "source_labels": ["__name__"],
                            "regex": "process_cpu_seconds_total|process_resident_memory_bytes",
                            "action": "keep",
                        }
                    ],
                }
                for service, target in (
                    ("prometheus", "prometheus:9090"),
                    ("grafana", "grafana:3000"),
                    ("loki", "loki:3100"),
                    ("tempo", "tempo:3200"),
                    ("mimir", "mimir:9009"),
                )
            ],
        },
        "mimir.json": {
            "multitenancy_enabled": True,
            "distributor": {
                "ha_tracker": {
                    "enable_ha_tracker": True,
                    "kvstore": {"store": "inmemory"},
                }
            },
            "ingest_storage": {"enabled": False},
            "server": {"http_listen_port": 9009},
            "blocks_storage": {
                "backend": "filesystem",
                "filesystem": {"dir": "/mimir/blocks"},
                "tsdb": {"dir": "/mimir/tsdb"},
                "bucket_store": {"sync_dir": "/mimir/sync"},
            },
            "compactor": {"data_dir": "/mimir/compactor"},
            "ingester": {"ring": {"replication_factor": 1}},
            "store_gateway": {"sharding_ring": {"replication_factor": 1}},
            "ruler_storage": {
                "backend": "filesystem",
                "filesystem": {"dir": "/mimir/rules"},
            },
            "limits": {
                "accept_ha_samples": True,
                "ha_cluster_label": "monitoring_zone",
                "ha_replica_label": "monitoring_replica",
                "ha_tracker_update_timeout": "5s",
                "ha_tracker_update_timeout_jitter_max": "1s",
                "ha_tracker_failover_timeout": "35s",
                "compactor_blocks_retention_period": "720h",
                "out_of_order_time_window": "2h",
                "promote_otel_resource_attributes": "service.name,platform.vps.id,platform.project.id,platform.application.id,platform.environment.id,platform.service.id,deployment.environment.name",
                "metric_relabel_configs": [
                    {
                        "source_labels": ["__name__"],
                        "regex": "(service_operation_duration(_seconds)?|storage_s3_object_size(_bytes)?)_(bucket|count|sum)",
                        "action": "drop",
                    }
                ],
            },
            "usage_stats": {"enabled": False},
        },
        "loki.json": {
            "auth_enabled": True,
            "server": {"http_listen_port": 3100},
            "common": {
                "instance_addr": "127.0.0.1",
                "path_prefix": "/loki/logs",
                "storage": {
                    "filesystem": {
                        "chunks_directory": "/loki/logs/chunks",
                        "rules_directory": "/loki/logs/rules",
                    }
                },
                "replication_factor": 1,
                "ring": {"kvstore": {"store": "inmemory"}},
            },
            "schema_config": {
                "configs": [
                    {
                        "from": "2024-01-01",
                        "store": "tsdb",
                        "object_store": "filesystem",
                        "schema": "v13",
                        "index": {"prefix": "index_", "period": "24h"},
                    }
                ]
            },
            "ingester": {"wal": {"dir": "/loki/logs/wal"}},
            "limits_config": {"retention_period": "336h"},
            "compactor": {
                "working_directory": "/loki/logs/compactor",
                "retention_enabled": True,
                "delete_request_store": "filesystem",
            },
            "analytics": {"reporting_enabled": False},
        },
        "tempo.json": {
            "multitenancy_enabled": True,
            "server": {"http_listen_port": 3200},
            "querier": {"max_concurrent_queries": 4},
            "query_frontend": {
                "search": {"concurrent_jobs": 4},
                "metrics": {"concurrent_jobs": 4},
                "trace_by_id": {"concurrent_shards": 4},
            },
            "distributor": {
                "receivers": {
                    "otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}
                }
            },
            "compactor": {"compaction": {"block_retention": "168h"}},
            "storage": {
                "trace": {
                    "backend": "local",
                    "wal": {"path": "/var/tempo/wal"},
                    "local": {"path": "/var/tempo/blocks"},
                }
            },
            "usage_report": {"reporting_enabled": False},
        },
    }
    if grafana_url:
        services["grafana"]["environment"].update(
            {
                "GF_SERVER_ROOT_URL": grafana_url + "/",
                "GF_SECURITY_COOKIE_SECURE": "true",
                "GF_AUTH_DISABLE_LOGIN_FORM": "true",
                # Viewer can run Explore queries and still cannot save dashboards.
                "GF_USERS_VIEWERS_CAN_EDIT": "true",
            }
        )
        configs["grafana.json"] = {
            "apiVersion": 1,
            "deleteDatasources": [
                {"name": name, "orgId": 1}
                for name in ("Prometheus", "VPS metrics", "Loki", "Tempo")
            ],
        }
    from platform_backend.modules.observability.dashboards import (
        INFRASTRUCTURE_DASHBOARDS,
    )

    grafana_volumes = services["grafana"]["volumes"]
    grafana_volumes.append(
        mounted(
            "dashboard-provider.json",
            "/etc/grafana/provisioning/dashboards/platform.yaml",
        )
    )
    configs["dashboard-provider.json"] = {
        "apiVersion": 1,
        "providers": [
            {
                "name": "Platform",
                "type": "file",
                "folder": "Платформа",
                "allowUiUpdates": False,
                "options": {"path": "/platform-dashboards"},
            }
        ],
    }
    for dashboard in INFRASTRUCTURE_DASHBOARDS:
        filename = dashboard["uid"] + ".json"
        datasource = {
            "type": "prometheus",
            "uid": "platform-prometheus" if grafana_url else "infrastructure-mimir",
        }
        configs[filename] = {
            **dashboard,
            "panels": [
                {**panel, "datasource": datasource} for panel in dashboard["panels"]
            ],
        }
        if "templating" in dashboard:
            configs[filename]["templating"] = {
                "list": [
                    {**variable, "datasource": datasource}
                    for variable in dashboard["templating"]["list"]
                ]
            }
        grafana_volumes.append(mounted(filename, "/platform-dashboards/" + filename))
    return {
        **{name: json.dumps(config) for name, config in configs.items()},
        **({"collector.json": collector_config} if collector_config else {}),
        "gateway.py": Path(otlp_gateway.__file__).read_text(),
        "otlp_journal.py": Path(otlp_journal.__file__).read_text(),
        "signing-key": key,
    }
