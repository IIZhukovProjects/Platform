"""Standard Grafana dashboards, using tenant-bound Platform data sources."""

from copy import deepcopy

PROMETHEUS = {"type": "prometheus", "uid": "platform-prometheus"}
AVAILABLE_PROMETHEUS = {"type": "prometheus", "uid": "platform-prometheus-available"}
LOKI = {"type": "loki", "uid": "platform-loki"}
TEMPO = {"type": "tempo", "uid": "platform-tempo"}
VPS_FILTER = 'platform_vps_id=~"${vps:regex}",platform_vps_id!=""'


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


def age_stat(title, expression, legend=None):
    panel = metric(title, expression, "s", legend)
    panel["type"] = "stat"
    panel["targets"][0].update(instant=True, range=False)
    panel["fieldConfig"]["defaults"]["noValue"] = "Нет свежих данных"
    return panel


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
                '1 - avg by (platform_vps_id) (rate(system_cpu_time{state="idle",' + VPS_FILTER + '}[5m]))',
                "percentunit",
                "{{platform_vps_id}}",
            ),
            metric(
                "Память",
                'max by (platform_vps_id) (system_memory_usage{state="used",' + VPS_FILTER + '})',
                "bytes",
                "{{platform_vps_id}}",
            ),
            metric(
                "Занято на корневом разделе",
                'max by (platform_vps_id) (system_filesystem_usage{mountpoint="/",state="used",' + VPS_FILTER + '})',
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


FILTER = 'platform_application_id=~"$application",platform_environment_id=~"$environment",service_name=~"$service"'


def project_variables(*, include_control_plane=False):
    app_series = "probe_success"
    env_series = 'probe_success{platform_application_id=~"$application"}'
    service_labels = '__name__=~"probe_success|container_memory_usage_total"'
    if include_control_plane:
        # Platform's control plane has scrape and container labels even when it
        # has no registered delivery instance for a service-readiness probe.
        scoped_series = (
            '__name__=~"probe_success|container_memory_usage_total|http_server_request_duration_count",'
            'application!="",platform_application_id!="",platform_environment!="",platform_environment_id!=""'
        )
        app_series = "{" + scoped_series + "}"
        env_series = "{" + scoped_series + ',platform_application_id=~"$application"}'
        service_labels = scoped_series + ',service_name!=""'

    return {"list": [
        {"name": name, "label": label, "type": "query", "datasource": PROMETHEUS,
         "query": ('query_result(count by (application,platform_application_id) (' + app_series + '))' if name == "application" else
                   'query_result(label_join(count by (application,platform_environment,platform_environment_id) (' + env_series + '),"environment_label"," · ","application","platform_environment"))' if name == "environment" else
                   'label_values({' + service_labels + ',platform_application_id=~"$application",platform_environment_id=~"$environment"},service_name)'),
         "regex": ('/application="(?<text>[^\"]+)".*platform_application_id="(?<value>[^\"]+)"/' if name == "application" else
                   '/environment_label="(?<text>[^\"]+)".*platform_environment_id="(?<value>[^\"]+)"/' if name == "environment" else ""), "refresh": 1,
         "multi": True, "includeAll": True, "allValue": ".*",
         "current": {"text": "All", "value": "$__all"}}
        for name, label, field in (("application", "Приложение", "platform_application_id"),
                                   ("environment", "Окружение", "platform_environment_id"),
                                   ("service", "Сервис", "service_name"))
    ]}


def project_dashboards(project, *, include_control_plane=False):
    selector = "{" + FILTER + "}"
    overview = board("platform-application", project.name + " · Сервисы", (
        metric("Готовность инстансов", 'probe_success{job="service-readiness",' + FILTER + '}', legend="{{application}} · {{service_name}} · {{platform_instance_id}}"),
        metric("Публичные адреса", 'probe_success{job="public-endpoints"}', legend="{{instance}}"),
        metric("HTTP · запросы/с", "sum by (job,http_route) (rate(http_server_request_duration_count" + selector + "[$__rate_interval]))", "reqps"),
        metric("HTTP · 5xx/с", 'sum by (job) (rate(http_server_request_duration_count{' + FILTER + ',http_response_status_code=~"5.."}[$__rate_interval]))', "reqps"),
        metric("HTTP · p95", "histogram_quantile(0.95,sum by (job,le) (rate(http_server_request_duration_bucket" + selector + "[$__rate_interval])))", "s"),
        metric("CPU · ядра", "sum by (service_name,container_name) (rate(container_cpu_usage_total" + selector + "[$__rate_interval])) / 1e9"),
        metric("Память инстансов", "container_memory_usage_total" + selector, "bytes", "{{service_name}} · {{container_name}}"),
        metric("Память · доля квоты", "container_memory_usage_total" + selector + " / container_memory_usage_limit", "percentunit"),
        metric("CPU · доля ограниченных периодов", "rate(container_cpu_throttling_data_throttled_periods" + selector + "[$__rate_interval]) / clamp_min(rate(container_cpu_throttling_data_periods[$__rate_interval]),1)", "percentunit"),
        metric("Сеть контейнеров · байт/с", "sum by (service_name,container_name) (rate(container_network_io_usage_rx_bytes" + selector + "[$__rate_interval]) + rate(container_network_io_usage_tx_bytes" + selector + "[$__rate_interval]))", "Bps"),
        metric("HTTP-клиенты · запросы/с", "sum by (job) (rate(http_client_duration_count" + selector + "[$__rate_interval]))", "reqps"),
        metric("Активные алерты", 'ALERTS{alertstate="firing"}', legend="{{alertname}} · {{service_name}}"),
    ))
    logs = board("platform-project-logs", project.name + " · Логи", (
        {"title": "stdout / stderr сервисов", "type": "logs", "datasource": LOKI,
         "options": {"showTime": True, "showLabels": True, "wrapLogMessage": True, "sortOrder": "Descending"},
         "targets": [{"refId": "A", "expr": '{service_name=~".+",' + FILTER + '}'}]},
        {"title": "Ошибки", "type": "logs", "datasource": LOKI,
         "targets": [{"refId": "A", "expr": '{service_name=~".+",' + FILTER + '} |~ "(?i)error|exception|critical|traceback"'}]},
    ))
    traces = board("platform-project-traces", project.name + " · Трассировки", (
        {"title": "Трассировки за выбранный период", "type": "table", "datasource": TEMPO,
         "targets": [{"refId": "A", "datasource": TEMPO, "queryType": "traceql",
                      "query": "{}", "filters": [], "limit": 20, "spss": 3, "tableType": "traces"}]},
    ))
    traces["time"] = {"from": "now-15m", "to": "now"}
    traces["refresh"] = ""
    traces["panels"][0]["gridPos"] = {"x": 0, "y": 0, "w": 24, "h": 12}
    for dashboard in (overview, logs):
        dashboard["templating"] = project_variables(include_control_plane=include_control_plane)
    for dashboard in (overview, logs, traces):
        dashboard["tags"] += ["project", project.slug]
        dashboard["links"] = [{"type": "dashboards", "tags": [project.slug], "title": project.name, "asDropdown": True, "includeVars": True, "keepTime": True}]
    extra = []
    queries = {
        "vpn": [("RTT туннелей", "vpn_transport_rtt_ms", "ms"), ("Потери", "vpn_transport_loss_ratio", "percentunit"), ("Активные пиры", "vpn_wg_recent_handshake_peers", "short"), ("Входящий трафик", "rate(vpn_transport_received_bytes[$__rate_interval])", "Bps"), ("Исходящий трафик", "rate(vpn_transport_sent_bytes[$__rate_interval])", "Bps")],
        "ai-gateway": [("Очередь генерации", "gateway_media_queue_depth", "short"), ("Возраст старой задачи", "gateway_media_queue_oldest_seconds", "s"), ("Heartbeat воркера", "time() - gateway_media_worker_heartbeat", "s"), ("RPS Gateway", "sum by (job) (rate(gateway_http_requests[$__rate_interval]))", "reqps")],
        "banger": [("Очередь изображений", "image_outbox_pending", "short"), ("Комнаты", "game_rooms", "short"), ("Операции/с", "sum by (job) (rate(service_operation_calls[$__rate_interval]))", "ops")],
    }.get(project.slug, [])
    if queries:
        extra.append(board("platform-project-runtime", project.name + " · Работа приложения", tuple(metric(*query) for query in queries)))
        extra[-1]["tags"] += ["project", project.slug]
    return (overview, logs, traces, *extra)


# Kept for consumers that need a generic provisioned dashboard.
from types import SimpleNamespace
PROJECT_DASHBOARD = project_dashboards(SimpleNamespace(name="Проект", slug="project"))[0]

INFRASTRUCTURE_DASHBOARDS[0]["panels"].extend([
    {**metric("Свободное место на VPS", 'system_filesystem_usage{mountpoint="/",state="free",' + VPS_FILTER + '}', "bytes", "{{platform_vps_id}}"), "id": 4, "gridPos": {"x":12,"y":8,"w":12,"h":8}},
    {**metric("Load average · 1 минута", 'system_cpu_load_average_1m{' + VPS_FILTER + '}', legend="{{platform_vps_id}}"), "id":5, "gridPos":{"x":0,"y":16,"w":12,"h":8}},
    {**metric("Активные алерты", 'ALERTS{alertstate="firing",' + VPS_FILTER + '}', legend="{{alertname}} · {{vps_name}}"), "id":6, "gridPos":{"x":12,"y":16,"w":12,"h":8}},
    {
        **age_stat("Возраст точки нагрузки CPU", 'time() - max by (platform_vps_id) (timestamp(system_cpu_load_average_1m{' + VPS_FILTER + '}))',
                   legend="{{platform_vps_id}}"),
        "id": 7,
        "gridPos": {"x": 0, "y": 24, "w": 12, "h": 8},
        "options": {"textMode": "value_and_name"},
    },
])
INFRASTRUCTURE_DASHBOARDS[0]["templating"] = {"list": [{
    "name": "vps", "label": "VPS", "type": "query", "datasource": PROMETHEUS,
    "query": 'label_values(system_cpu_time{platform_vps_id!=""},platform_vps_id)',
    "refresh": 1, "includeAll": True, "allValue": ".*", "current": {"text": "All", "value": "$__all"},
}]}


def available_dashboard(dashboard):
    result = deepcopy(dashboard)
    panels = result["panels"]
    if result.get("uid") == "platform-application":
        expression = "time() - max(timestamp(http_server_request_duration_count{" + FILTER + "}))"
        already_present = any(
            panel.get("type") == "stat" and any(target.get("expr") == expression for target in panel.get("targets", []))
            for panel in panels
        )
        if not already_present:
            next_row = max((panel["gridPos"]["y"] + panel["gridPos"]["h"] for panel in panels), default=0)
            panels.append({
                **age_stat("Возраст последней HTTP-метрики", expression),
                "id": max((panel["id"] for panel in panels), default=0) + 1,
                "gridPos": {"x": 0, "y": next_row, "w": 12, "h": 8},
            })
    for panel in panels:
        strict = any(target.get("expr", "").startswith("ALERTS") for target in panel.get("targets", []))
        if not strict and panel.get("datasource") == PROMETHEUS:
            panel["datasource"] = AVAILABLE_PROMETHEUS.copy()
    for variable in result.get("templating", {}).get("list", []):
        if variable.get("datasource") == PROMETHEUS:
            variable["datasource"] = AVAILABLE_PROMETHEUS.copy()
    return result
