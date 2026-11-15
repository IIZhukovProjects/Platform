"""Standard Grafana dashboards, using tenant-bound Platform data sources."""

PROMETHEUS = {"type": "prometheus", "uid": "platform-prometheus"}
LOKI = {"type": "loki", "uid": "platform-loki"}


def metric(title, expression, unit="short", legend=None):
    target = {"refId": "A", "expr": expression}
    if legend:
        target["legendFormat"] = legend
    return {
        "title": title,
        "type": "timeseries",
        "datasource": PROMETHEUS,
        "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
        "targets": [target],
    }


def board(uid, title, panels):
    return {
        "uid": uid,
        "title": title,
        "schemaVersion": 39,
        "tags": ["platform"],
        "refresh": "1m",
        "time": {"from": "now-1h", "to": "now"},
        "panels": [
            {
                **panel,
                "id": index + 1,
                "gridPos": {"x": index % 2 * 12, "y": index // 2 * 8, "w": 12, "h": 8},
            }
            for index, panel in enumerate(panels)
        ],
    }


INFRASTRUCTURE_DASHBOARDS = (
    board(
        "platform-vps",
        "Платформа · VPS",
        (
            metric(
                "CPU",
                '1 - avg by (platform_vps_id) (rate(system_cpu_time{state="idle"}[5m]))',
                "percentunit",
                "{{platform_vps_id}}",
            ),
            metric(
                "Память",
                'sum by (platform_vps_id) (system_memory_usage{state!="free"})',
                "bytes",
                "{{platform_vps_id}}",
            ),
            metric(
                "Занято на корневом разделе",
                'max by (platform_vps_id) (system_filesystem_usage{mountpoint="/",state="used"})',
                "bytes",
                "{{platform_vps_id}}",
            ),
        ),
    ),
    board(
        "platform-databases",
        "Платформа · Базы данных",
        (
            metric(
                "Состояние кластеров",
                "max by (platform_cluster_id,platform_engine) (platform_database_up)",
            ),
            metric(
                "CPU, ядра",
                "sum by (platform_cluster_id,platform_engine) (rate(platform_database_cpu_seconds_total[5m]))",
            ),
            metric(
                "Память контейнеров",
                "sum by (platform_cluster_id,platform_engine) (platform_database_memory_bytes)",
                "bytes",
            ),
            metric(
                "PostgreSQL · соединения",
                "sum by (platform_cluster_id) (platform_postgresql_connections)",
            ),
            metric(
                "PostgreSQL · транзакции/с",
                "sum by (platform_cluster_id) (rate(platform_postgresql_transactions_total[5m]))",
                "ops",
            ),
            metric(
                "KV · операции/с",
                "sum by (platform_cluster_id) (platform_kv_operations_per_second)",
                "ops",
            ),
        ),
    ),
    board(
        "platform-ingress",
        "Платформа · Ingress",
        (
            metric(
                "HTTP-запросы в секунду",
                "sum by (platform_pool_id) (rate(platform_ingress_requests_total[5m]))",
                "reqps",
            ),
            metric(
                "Активные соединения",
                "sum by (platform_pool_id) (platform_ingress_connections)",
            ),
            metric("Доступные узлы", "sum by (platform_pool_id) (platform_ingress_up)"),
        ),
    ),
    board(
        "platform-telemetry",
        "Платформа · Наблюдаемость",
        (
            metric("Доступность компонентов", "max by (job) (up)"),
            metric(
                "CPU компонентов", "sum by (job) (rate(process_cpu_seconds_total[5m]))"
            ),
            metric(
                "Память компонентов",
                "sum by (job) (process_resident_memory_bytes)",
                "bytes",
            ),
        ),
    ),
)

PROJECT_DASHBOARD = board(
    "platform-application",
    "Проект · Сервисы",
    (
        metric(
            "HTTP-запросы в секунду",
            "sum by (job) (rate(http_server_request_duration_count[5m]))",
            "reqps",
        ),
        metric(
            "HTTP 5xx в секунду",
            'sum by (job) (rate(http_server_request_duration_count{http_response_status_code=~"5.."}[5m]))',
            "reqps",
        ),
        metric(
            "Задержка HTTP p95",
            "histogram_quantile(0.95, sum by (job,le) (rate(http_server_request_duration_bucket[5m])))",
            "s",
        ),
        {
            "title": "Логи сервисов",
            "type": "logs",
            "datasource": LOKI,
            "targets": [{"refId": "A", "expr": '{service_name=~".+"}'}],
        },
    ),
)
