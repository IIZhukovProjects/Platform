"""Standard, private Prometheus + Blackbox + Alertmanager deployment."""

import json

from platform_backend.modules.observability.host_samples import (
    MAX_FILESYSTEMS,
    PERSISTENT_FILESYSTEM_TYPES,
)
from platform_backend.modules.observability.otlp_gateway import (
    INFRASTRUCTURE_SCOPE,
    issue_collection_token,
    issue_monitoring_token,
)

DIRECTORIES = ("volume-prometheus", "volume-alertmanager")
VERSION = 7
PORT = 19090
ALERTMANAGER_PORT = 19093
PERSISTENT_FILESYSTEMS = "|".join(
    (*PERSISTENT_FILESYSTEM_TYPES, "ceph", "cifs", "glusterfs", "nfs", "nfs4")
)


def rule(name, expression, duration, summary, *, severity="warning"):
    return {
        "alert": name,
        "expr": expression,
        "for": duration,
        "labels": {"severity": severity},
        "annotations": {
            "summary": summary,
            "description": "{{ $labels.project }} {{ $labels.application }} {{ $labels.platform_environment }} {{ $labels.service_name }} {{ $labels.vps_name }} {{ $labels.instance }}",
        },
    }


def host_series(name, filters="", rate=False):
    # Explicit ICMP equality enables the infrastructure remote-read selector;
    # direct/local counters remain the fallback during the first rate window.
    def selected(icmp):
        label = "platform_collection_transport" + ('="icmp"' if icmp else '!="icmp"')
        value = name + "{" + label + ("," + filters if filters else "") + "}"
        return "rate(" + value + "[5m])" if rate else value

    return (
        "("
        + selected(True)
        + " or on(platform_vps_id,cpu,state,mountpoint) "
        + selected(False)
        + ")"
    )


def vps_pressure():
    host = "platform_vps_id,vps_name"

    def usage(transport, metric, states, matchers="", *, group=host):
        scoped = f'{transport},platform_vps_id!=""{matchers}'
        selected = f'{metric}{{{scoped},state=~"{states}"}}'
        values = f"max by ({group},state) ({selected})"
        total = f"sum by ({group}) ({values})"
        used = f'max by ({group}) ({metric}{{{scoped},state="used"}})'
        count = states.count("|") + 1
        return f"(({used} / {total}) and ({total} > 0) and (count by ({group}) ({values}) == {count}))"

    def by_transport(transport):
        cpu = f'system_cpu_time{{{transport},state="idle",platform_vps_id!=""}}'
        idle = f"max by ({host},cpu) (rate({cpu}[5m]))"
        return (
            f"clamp(1 - avg by ({host}) ({idle}), 0, 1)",
            usage(transport, "system_memory_usage", "used|free|buffered|cached"),
            # The root-only ICMP feed does not carry a filesystem type.
            usage(
                transport,
                "system_filesystem_usage",
                "used|free",
                f',mountpoint="/",type=~"{PERSISTENT_FILESYSTEMS}|"',
            ),
        )

    icmp, direct = (
        'platform_collection_transport="icmp"',
        'platform_collection_transport!="icmp"',
    )
    cpu, memory, root = (
        f"topk by (platform_vps_id) (1, ({preferred}) or on (platform_vps_id) ({fallback}))"
        for preferred, fallback in zip(
            by_transport(icmp), by_transport(direct), strict=True
        )
    )
    persistent = f'device!="",type=~"{PERSISTENT_FILESYSTEMS}"'
    preferred, fallback = (
        usage(
            transport,
            "system_filesystem_usage",
            "used|free",
            f',mountpoint!="",mountpoint!="/",{persistent}',
            group=f"{host},device,mountpoint",
        )
        for transport in (icmp, direct)
    )
    root_device = (
        "group by (platform_vps_id,device) (system_filesystem_usage"
        f'{{platform_vps_id!="",mountpoint="/",{persistent}}})'
    )
    # Bind mounts of the same device share capacity. Keep its stable device
    # identity and account for the root device only in the root rule branch.
    direct_device = f"({fallback} unless on (platform_vps_id,mountpoint) {preferred})"
    by_device = f"topk by (platform_vps_id,device) (1, {preferred} or on (platform_vps_id,device) {direct_device})"
    extra = f"topk by (platform_vps_id) ({MAX_FILESYSTEMS - 1}, {by_device} unless on (platform_vps_id,device) ({root_device}))"
    disk = f"({root} or {extra})"
    return tuple(f"{signal} > 0.80" for signal in (cpu, memory, disk))


def alert_rules():
    cpu_pressure, memory_pressure, disk_pressure = vps_pressure()
    return {
        "groups": [
            {
                "name": "platform-availability",
                "interval": "30s",
                "rules": [
                    rule(
                        "VPSUnavailable",
                        'probe_success{job="vps-availability"} == 0',
                        "2m",
                        "VPS недоступна из сети мониторинга",
                        severity="critical",
                    ),
                    rule(
                        "CollectorNoSamples",
                        'up{job="host-telemetry"} == 1 unless on(platform_vps_id) count by(platform_vps_id) '
                        + host_series("system_memory_usage"),
                        "5m",
                        "Коллектор VPS не поставляет метрики",
                    ),
                    rule(
                        "CollectorUnavailable",
                        'up{job="host-telemetry"} == 0',
                        "3m",
                        "Коллектор метрик VPS недоступен",
                    ),
                    rule(
                        "ServiceUnavailable",
                        'max by (platform_project_id,platform_application_id,platform_environment_id,platform_environment,platform_service_id,project,application,service_name) (probe_success{job="service-readiness"}) == 0',
                        "2m",
                        "Сервис: нет ни одного готового инстанса",
                        severity="critical",
                    ),
                    rule(
                        "ServiceReplicaUnavailable",
                        'probe_success{job="service-readiness"} == 0',
                        "5m",
                        "Инстанс сервиса не готов",
                    ),
                    rule(
                        "PublicEndpointUnavailable",
                        'probe_success{job="public-endpoints"} == 0',
                        "3m",
                        "Публичный адрес недоступен",
                        severity="critical",
                    ),
                    rule(
                        "VPSHighCPU",
                        cpu_pressure,
                        "15m",
                        "CPU VPS выше 80% в течение 15 минут",
                        severity="critical",
                    ),
                    rule(
                        "VPSHighMemory",
                        memory_pressure,
                        "10m",
                        "Занято более 80% памяти VPS",
                        severity="critical",
                    ),
                    rule(
                        "VPSDiskAlmostFull",
                        disk_pressure,
                        "10m",
                        "На файловой системе VPS занято более 80% доступного места",
                        severity="critical",
                    ),
                    rule(
                        "ServiceMemoryNearLimit",
                        'container_memory_usage_total{platform_project_id!=""} / container_memory_usage_limit > 0.90',
                        "10m",
                        "Память инстанса приближается к лимиту",
                    ),
                    rule(
                        "ServiceCPUThrottled",
                        'rate(container_cpu_throttling_data_throttled_periods{platform_project_id!=""}[5m]) / clamp_min(rate(container_cpu_throttling_data_periods[5m]), 1) > 0.25',
                        "10m",
                        "Инстанс ограничивается квотой CPU",
                    ),
                    rule(
                        "DatabaseUnavailable",
                        "max by (platform_cluster_id,platform_engine) (platform_database_up) == 0",
                        "3m",
                        "Кластер базы данных не проходит проверку",
                        severity="critical",
                    ),
                    rule(
                        "IngressUnavailable",
                        "max by (platform_pool_id) (platform_ingress_up) == 0",
                        "2m",
                        "Нет доступных узлов ingress",
                        severity="critical",
                    ),
                    rule(
                        "LogCollectorUnavailable",
                        'up{job="platform-log-forwarder"} == 0',
                        "3m",
                        "Сборщик логов VPS недоступен",
                    ),
                    rule(
                        "LogsDiscarded",
                        'increase({__name__=~"loki_write_dropped_entries(_total)?"}[5m]) > 0',
                        "2m",
                        "Хранилище отклоняет записи логов",
                    ),
                    rule(
                        "LogDiscoveryFailing",
                        "increase(prometheus_sd_refresh_failures_total[5m]) > 0",
                        "5m",
                        "Сборщик не получает список контейнеров Docker",
                    ),
                    rule(
                        "TelemetryDeliveryFailed",
                        "(prometheus_remote_storage_samples_pending > 0) and on(remote_name,url) (time() - prometheus_remote_storage_queue_highest_sent_timestamp_seconds > 120)",
                        "3m",
                        "Метрики не доставляются в хранилище",
                    ),
                    rule(
                        "TelemetryGatewayUnavailable",
                        'probe_success{job="telemetry-gateway"} == 0',
                        "3m",
                        "Шлюз телеметрии недоступен",
                        severity="critical",
                    ),
                    rule(
                        "TelemetryDeliveryDiscarded",
                        "increase(prometheus_remote_storage_samples_failed_total[5m]) > 0",
                        "2m",
                        "Хранилище отклоняет метрики",
                    ),
                ],
            }
        ]
    }


def telegram_config(enabled=True):
    config = {
        "global": {"resolve_timeout": "5m"},
        "route": {
            "receiver": "telegram",
            "group_by": [
                "alertname",
                "platform_project_id",
                "platform_service_id",
                "platform_vps_id",
            ],
            "group_wait": "30s",
            "group_interval": "5m",
            "repeat_interval": "4h",
        },
        "receivers": [
            {
                "name": "telegram",
                "telegram_configs": [
                    {
                        "bot_token_file": "/etc/monitoring/telegram-token",
                        "chat_id_file": "/etc/monitoring/telegram-chat-id",
                        "send_resolved": True,
                        "parse_mode": "",
                        "message": "{{ .Status | toUpper }} · Platform\n{{ range .Alerts }}{{ .Annotations.summary }}\n{{ .Annotations.description }}\n{{ end }}",
                    }
                ],
            }
        ],
        "inhibit_rules": [
            {
                "source_matchers": ['alertname="VPSUnavailable"'],
                "target_matchers": [
                    'alertname=~"CollectorUnavailable|CollectorNoSamples|ServiceReplicaUnavailable|VPSHighCPU|VPSHighMemory|VPSDiskAlmostFull"'
                ],
                "equal": ["platform_vps_id"],
            },
            {
                "source_matchers": ['alertname="ServiceUnavailable"'],
                "target_matchers": ['alertname="ServiceReplicaUnavailable"'],
                "equal": [
                    "platform_project_id",
                    "platform_application_id",
                    "platform_environment_id",
                    "platform_service_id",
                ],
            },
        ],
    }
    if not enabled:
        for receiver in config["receivers"]:
            receiver.pop("telegram_configs", None)
    return config


def render_monitoring(
    address,
    gateway,
    key,
    configuration,
    credentials,
    catalog,
    *,
    site="primary",
    host_id=None,
    telegram_enabled=None,
):
    centrals = catalog.get("centralSites", [])
    ha = len(centrals) == 2
    telegram_enabled = (
        getattr(configuration, "telegramEnabled", True)
        if telegram_enabled is None
        else telegram_enabled
    )
    files = {
        "alerts.json": json.dumps(alert_rules()),
        "alertmanager.json": json.dumps(telegram_config(telegram_enabled)),
        "telegram-token": credentials["token"],
        "telegram-chat-id": credentials["chatId"],
        "web.json": json.dumps(
            {"basic_auth_users": {"platform": credentials["webPasswordHash"]}}
        ),
        "web-password": credentials["webPassword"],
        "blackbox.json": json.dumps(
            {
                "modules": {
                    "http_ready": {
                        "prober": "http",
                        "timeout": "8s",
                        "http": {
                            "valid_status_codes": [200],
                            "preferred_ip_protocol": "ip4",
                        },
                    },
                    "http_s3": {
                        "prober": "http",
                        "timeout": "8s",
                        "http": {
                            "valid_status_codes": [200, 403, 404],
                            "preferred_ip_protocol": "ip4",
                        },
                    },
                    "http_2xx": {
                        "prober": "http",
                        "timeout": "8s",
                        "http": {
                            "valid_status_codes": [200, 204],
                            "preferred_ip_protocol": "ip4",
                        },
                    },
                    "http_public": {
                        "prober": "http",
                        "timeout": "8s",
                        "http": {
                            "valid_status_codes": [
                                200,
                                201,
                                204,
                                301,
                                302,
                                307,
                                308,
                                401,
                                403,
                            ],
                            "preferred_ip_protocol": "ip4",
                        },
                    },
                    "tcp": {"prober": "tcp", "timeout": "5s"},
                }
            }
        ),
    }
    hosts = catalog["hosts"]
    host_labels = {
        h["id"]: {"platform_vps_id": h["id"], "vps_name": h["name"]} for h in hosts
    }
    # Relayed hosts still export container and log-collector health here;
    # their system.* receiver is removed by render_host, avoiding duplicates.
    files["hosts.json"] = json.dumps(
        [
            {"targets": [h["address"] + ":19464"], "labels": host_labels[h["id"]]}
            for h in hosts
        ]
    )
    files["vps.json"] = json.dumps(
        [
            {"targets": [h["address"] + ":22"], "labels": host_labels[h["id"]]}
            for h in hosts
        ]
    )
    files["services.json"] = json.dumps(
        [
            {
                "targets": [f"http://{w['address']}:{w['port']}{w['healthPath']}"],
                "labels": {**w["labels"], **host_labels.get(w["vpsId"], {})},
            }
            for w in catalog["workloads"]
        ]
    )
    files["public.json"] = json.dumps(catalog.get("public", []))
    relabel = [
        {"source_labels": ["__address__"], "target_label": "__param_target"},
        {"source_labels": ["__param_target"], "target_label": "instance"},
        {"target_label": "__address__", "replacement": "blackbox:9115"},
    ]
    scrapes = [
        {
            "job_name": "host-telemetry",
            "file_sd_configs": [{"files": ["/etc/monitoring/hosts.json"]}],
            "honor_labels": True,
            "basic_auth": {
                "username": "platform",
                "password_file": "/etc/monitoring/web-password",
            },
        }
    ]
    for name, file, module in [
        ("vps-availability", "vps", "tcp"),
        ("service-readiness", "services", "http_ready"),
        ("public-endpoints", "public", "http_public"),
    ]:
        scrapes.append(
            {
                "job_name": name,
                "metrics_path": "/probe",
                "params": {"module": [module]},
                "file_sd_configs": [{"files": [f"/etc/monitoring/{file}.json"]}],
                "relabel_configs": relabel
                + (
                    [
                        {
                            "source_labels": ["probe_module"],
                            "regex": "(.+)",
                            "target_label": "__param_module",
                        }
                    ]
                    if file == "public"
                    else []
                ),
            }
        )
    gateway_targets = (
        [item["gateway"] + "/healthz" for item in centrals]
        if ha
        else [gateway + "/healthz"]
    )
    scrapes.append(
        {
            "job_name": "telemetry-gateway",
            "metrics_path": "/probe",
            "params": {"module": ["http_2xx"]},
            "static_configs": [
                {
                    "targets": gateway_targets,
                    "labels": {
                        "service_name": "telemetry-gateway",
                        "platform_project_id": configuration.platformProjectId or "",
                    },
                }
            ],
            "relabel_configs": relabel,
        }
    )
    scrapes += [
        {
            "job_name": "prometheus",
            "static_configs": [{"targets": ["127.0.0.1:9090"]}],
            "basic_auth": {
                "username": "platform",
                "password_file": "/etc/monitoring/web-password",
            },
        }
    ]
    if configuration.platformApiVpsIds:
        files["api-metrics-token"] = credentials["metricsToken"]
        targets = [
            host["address"] + ":8000"
            for host in hosts
            if host["id"] in configuration.platformApiVpsIds
        ]
        scrapes.append(
            {
                "job_name": "platform-api",
                "metrics_path": "/internal/metrics",
                "static_configs": [
                    {
                        "targets": targets,
                        "labels": {
                            "service_name": "platform-api",
                            "platform_project_id": configuration.platformProjectId
                            or "",
                            **catalog.get("coreLabels", {}),
                        },
                    }
                ],
                "authorization": {
                    "credentials_file": "/etc/monitoring/api-metrics-token"
                },
            }
        )
    remote = []
    for scope in [INFRASTRUCTURE_SCOPE, *(p["id"] for p in catalog["projects"])]:
        filename = "write-" + (
            "infrastructure" if scope == INFRASTRUCTURE_SCOPE else scope
        )
        files[filename] = issue_collection_token(
            bytes.fromhex(key), host_id or configuration.vpsId, scope
        )
        keep = (
            [{"source_labels": ["__name__"], "regex": "system_.*", "action": "drop"}]
            if scope == INFRASTRUCTURE_SCOPE
            else [
                {
                    "source_labels": ["platform_project_id"],
                    "regex": scope,
                    "action": "keep",
                }
            ]
        )
        remote.append(
            {
                "url": gateway + "/prometheus/write",
                "authorization": {"credentials_file": "/etc/monitoring/" + filename},
                "write_relabel_configs": keep,
                "queue_config": {
                    "capacity": 5000,
                    "max_shards": 2,
                    "max_samples_per_send": 1000,
                },
            }
        )
    files["infrastructure-read-token"] = issue_monitoring_token(
        bytes.fromhex(key), configuration.vpsId
    )
    reads = [
        {
            "url": gateway + "/prometheus/read",
            "authorization": {
                "credentials_file": "/etc/monitoring/infrastructure-read-token"
            },
            "read_recent": True,
            "filter_external_labels": False,
            "required_matchers": {"__name__": name},
        }
        for name in ("platform_database_up", "platform_ingress_up")
    ]
    reads.extend(
        {
            "url": gateway + "/prometheus/read",
            "authorization": {
                "credentials_file": "/etc/monitoring/infrastructure-read-token"
            },
            "read_recent": True,
            "filter_external_labels": False,
            "required_matchers": {
                "__name__": name,
                "platform_collection_transport": "icmp",
            },
        }
        for name in (
            "system_cpu_time",
            "system_memory_usage",
            "system_filesystem_usage",
        )
    )
    labels = {"monitoring_zone": configuration.zoneId}
    if ha:
        labels["monitoring_replica"] = site
    alert_targets = (
        [item["address"] + ":" + str(ALERTMANAGER_PORT) for item in centrals]
        if ha
        else ["alertmanager:9093"]
    )
    files["prometheus.json"] = json.dumps(
        {
            "global": {
                "scrape_interval": "30s",
                "evaluation_interval": "30s",
                "external_labels": labels,
            },
            "scrape_configs": scrapes,
            "rule_files": ["/etc/monitoring/alerts.json"],
            "remote_write": remote,
            "remote_read": reads,
            "alerting": {
                "alert_relabel_configs": [
                    {"action": "labeldrop", "regex": "monitoring_replica"}
                ],
                "alertmanagers": [
                    {
                        "static_configs": [{"targets": alert_targets}],
                        "basic_auth": {
                            "username": "platform",
                            "password_file": "/etc/monitoring/web-password",
                        },
                    }
                ],
            },
        }
    )
    services = {}

    def service(name, image, command, port=None, memory=128):
        value = {
            "image": image,
            "command": command,
            "restart": "unless-stopped",
            "user": "999:999",
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "mem_limit": f"{memory}m",
            "pids_limit": 96,
            "logging": {
                "driver": "local",
                "options": {"max-size": "10m", "max-file": "3"},
            },
            "volumes": [],
            "networks": ["monitoring"],
        }
        if port:
            value["ports"] = [
                {"target": port[0], "published": str(port[1]), "host_ip": address}
            ]
        services[name] = value
        return value

    service(
        "prometheus",
        "prom/prometheus:v3.5.0",
        [
            "--config.file=/etc/monitoring/prometheus.json",
            "--web.config.file=/etc/monitoring/web.json",
            "--storage.tsdb.path=/prometheus",
            "--storage.tsdb.retention.time=7d",
            "--storage.tsdb.retention.size=512MB",
        ],
        (9090, PORT),
        256,
    )["volumes"].append("./volume-prometheus:/prometheus")
    service(
        "alertmanager",
        "prom/alertmanager:v0.35.1",
        [
            "--config.file=/etc/monitoring/alertmanager.json",
            "--web.config.file=/etc/monitoring/web.json",
            "--storage.path=/alertmanager",
            "--cluster.listen-address=",
        ],
        (9093, ALERTMANAGER_PORT),
        96,
    )["volumes"].append("./volume-alertmanager:/alertmanager")
    if ha:
        am = services["alertmanager"]
        am["command"][-1:] = [
            "--cluster.listen-address=0.0.0.0:9094",
            "--cluster.advertise-address=" + address + ":19094",
            *[
                "--cluster.peer=" + item["address"] + ":19094"
                for item in centrals
                if item["address"] != address
            ],
        ]
        am["ports"] += [
            {
                "target": 9094,
                "published": "19094",
                "host_ip": address,
                "protocol": protocol,
            }
            for protocol in ("tcp", "udp")
        ]
    service(
        "blackbox",
        "prom/blackbox-exporter:v0.30.0",
        ["--config.file=/etc/monitoring/blackbox.json"],
        memory=96,
    )
    for name, value in services.items():
        selected = (
            {"alertmanager.json", "web.json", "telegram-token", "telegram-chat-id"}
            if name == "alertmanager"
            else {"blackbox.json"}
            if name == "blackbox"
            else {
                file
                for file in files
                if file
                not in {
                    "alertmanager.json",
                    "blackbox.json",
                    "telegram-token",
                    "telegram-chat-id",
                }
            }
        )
        value["volumes"].extend(
            "./" + file + ":/etc/monitoring/" + file + ":ro"
            for file in sorted(selected)
        )
    # Keep TCP MSS below the private overlay path MTU. Only this monitoring
    # bridge changes; agent, application and VPN interfaces remain untouched.
    files["compose.json"] = json.dumps(
        {
            "services": services,
            "networks": {
                "monitoring": {
                    "driver": "bridge",
                    "driver_opts": {"com.docker.network.driver.mtu": "1000"},
                }
            },
        }
    )
    return files
