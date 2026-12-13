from typing import Literal

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import RedirectResponse
from platform_backend.common.errors import DomainError
from platform_backend.modules.observability.active_alerts import ActiveAlert, ActiveAlerts
from platform_backend.modules.observability.grafana_links import project_explore, vps_dashboard
from platform_backend.modules.observability.host_metrics import HostMetrics
from platform_backend.modules.observability.infrastructure_series import resource_series
from platform_backend.modules.observability.widgets import Widgets
from .metrics import metric_response
from platform_backend.modules.observability.models import (
    HostCollector,
    MetricWidget,
    MetricWidgetDefinition,
    ObservabilityRuntime,
    ObservabilityWorkload,
    ObservabilityZone,
    ProjectObservabilityZone,
    ZoneDeployment,
)
from platform_backend.modules.observability.repository import CollectorRepository
from platform_backend.modules.observability.recovery_staging import (
    HoldId, HeldInspectWitness, RecoveryInspectRequest, RecoveryInspectResume,
)
from platform_backend.modules.observability.service import (
    BackupSchedules,
    CollectorService,
    JournalBackups,
    ProjectQueries,
)

from .requests import (
    AssignZone,
    ConfigureHostCollector,
    CreateZone,
    ConfigureZone,
    RecoveryPlacement,
    RetryZoneDeployment,
    JournalBackupRequest,
    JournalBackupScheduleRequest,
    JournalRestoreRequest,
    LogsQuery,
    MetricsQuery,
    MetricsRangeQuery,
)


def create_router(service, *, query_client_factory=None):
    from platform_backend.modules.observability.service import MonitoringService
    from .requests import ConfigureMonitoring
    monitoring = MonitoringService(service.repository)
    collectors = CollectorService(
        CollectorRepository(service.repository.store), service.repository
    )
    backups = JournalBackups(service.repository)
    schedules = BackupSchedules(backups)
    queries = ProjectQueries(service, query_client_factory)
    host_metrics = HostMetrics(queries)
    active_alerts = ActiveAlerts(queries, host_metrics)
    router = APIRouter(prefix="/api/v1", tags=["observability"])

    def public_grafana(request):
        grafana = getattr(request.app.state, "grafana", None)
        if grafana is None:
            raise DomainError("not_found", "Public Grafana is not configured")
        return grafana

    def traffic_repository(request):
        traffic = getattr(request.app.state, "traffic", None)
        return None if traffic is None else traffic.repository

    def scoped_links(project_id, request, service_id):
        return project_explore(
            public_grafana(request), request.state.principal, project_id, service_id,
            traffic=traffic_repository(request),
        )

    @router.get("/projects/{project_id}/observability/grafana-links")
    def grafana_links(project_id: str, request: Request, response: Response,
                      service_id: str | None = Query(None, alias="serviceId", min_length=1, max_length=90)):
        response.headers["Cache-Control"] = "no-store"
        return scoped_links(project_id, request, service_id)

    @router.get("/projects/{project_id}/observability/grafana-links/{signal}")
    def open_grafana(project_id: str, signal: Literal["metrics", "logs", "traces"], request: Request,
                     service_id: str | None = Query(None, alias="serviceId", min_length=1, max_length=90)):
        links = scoped_links(project_id, request, service_id)
        return RedirectResponse(links["explore"][signal], 303, headers={"Cache-Control": "no-store"})

    @router.get("/vps/{id}/observability/grafana-link")
    def grafana_host_link(id: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return vps_dashboard(public_grafana(request), host_metrics, request.state.principal, id,
                             traffic=traffic_repository(request))

    @router.get("/projects/{project_id}/observability/active-alerts", response_model=list[ActiveAlert])
    def project_active_alerts(project_id: str, request: Request, response: Response,
                              service_id: str | None = Query(None, alias="serviceId", min_length=1, max_length=90)):
        response.headers["Cache-Control"] = "no-store"
        return active_alerts.project(request.state.principal, project_id, service_id)

    @router.get("/vps/{id}/observability/active-alerts", response_model=list[ActiveAlert])
    def host_active_alerts(id: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return active_alerts.host(request.state.principal, id)

    def public_monitoring(configuration, actor):
        if configuration is not None:
            exclude = {
                "telegramSecretVersion", "telegramEnablePendingRevision", "hostCollectorGeneration",
            }
            if not actor.allows("secret.read", [configuration.platformProjectId]):
                exclude.add("telegramTokenSecretRef")
            return configuration.model_dump(mode="json", exclude=exclude)

    @router.get("/observability/zones/{id}/monitoring")
    def get_monitoring(id: str, request: Request):
        actor = request.state.principal
        return public_monitoring(monitoring.get(actor, id), actor)

    @router.post("/observability/zones/{id}/monitoring/reconcile")
    def reconcile_monitoring(id: str, request: Request, revision: int = Query(ge=1)):
        actor = request.state.principal
        return public_monitoring(monitoring.reconcile(actor, id, revision), actor)

    @router.delete("/observability/zones/{id}/monitoring")
    def disable_monitoring(id: str, request: Request, revision: int = Query(ge=1)):
        actor = request.state.principal
        return public_monitoring(monitoring.disable(actor, id, revision), actor)

    @router.put("/observability/zones/{id}/monitoring")
    def configure_monitoring(id: str, body: ConfigureMonitoring, request: Request):
        actor = request.state.principal
        return public_monitoring(monitoring.configure(
            actor, id, body.vpsId, body.platformProjectId,
            body.revision, body.telegramToken.get_secret_value() if body.telegramToken else None,
            body.telegramChatId, body.platformApiVpsIds, token_reference=body.telegramTokenSecretRef,
        ), actor)

    @router.get("/data-clusters/{id}/prometheus-metrics")
    def cluster_metrics(id: str, request: Request, seconds: int = Query(3600, ge=60, le=86400)):
        actor = request.state.principal
        cluster = request.app.state.data.get(actor, "clusters", id)
        return metric_response(
            resource_series(queries, "database", id, seconds, 60, cluster.kind), source="mimir",
        )

    @router.get("/traffic/pools/{id}/prometheus-metrics")
    def ingress_metrics(id: str, request: Request, seconds: int = Query(3600, ge=60, le=86400)):
        request.app.state.traffic.get(request.state.principal, id)
        return metric_response(resource_series(queries, "ingress", id, seconds, 60), source="mimir")

    @router.get('/vps/metrics/latest')
    def latest_vps_metrics(request: Request, ids: str = Query(min_length=1, max_length=8192)):
        series, errors = host_metrics.latest_many(request.state.principal, ids.split(','))
        result = metric_response((series, 30), source='mimir')
        result['errors'] = errors
        return result

    @router.get("/vps/{id}/prometheus-metrics")
    def prometheus_metrics(
        id: str,
        request: Request,
        seconds: int = Query(3600, ge=60, le=86400),
        step: int = Query(15, ge=1, le=86400),
        latest: bool = False,
    ):
        return metric_response(
            host_metrics.read(request.state.principal, id, seconds, step, latest),
            source="mimir",
        )

    widgets = Widgets(queries)
    widget_path = "/projects/{project_id}/observability/widgets"

    @router.get(widget_path, response_model=list[MetricWidget])
    def list_widgets(project_id: str, request: Request):
        return widgets.list(request.state.principal, project_id)

    @router.post(widget_path, response_model=MetricWidget, status_code=201)
    def create_widget(project_id: str, body: MetricWidgetDefinition, request: Request):
        return widgets.save(request.state.principal, project_id, body)

    @router.put(widget_path + "/{widget_id}", response_model=MetricWidget)
    def update_widget(
        project_id: str, widget_id: str, body: MetricWidgetDefinition,
        request: Request, revision: int = Query(ge=1),
    ):
        return widgets.save(request.state.principal, project_id, body, widget_id, revision)

    @router.delete(widget_path + "/{widget_id}", status_code=204)
    def delete_widget(
        project_id: str, widget_id: str, request: Request, revision: int = Query(ge=1)
    ):
        widgets.remove(request.state.principal, project_id, widget_id, revision)
        return Response(status_code=204)

    @router.get(widget_path + "/{widget_id}/result")
    def read_widget(project_id: str, widget_id: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return widgets.evaluate(request.state.principal, project_id, widget_id)

    @router.post(
        "/observability/zones", response_model=ObservabilityZone, status_code=201
    )
    def create(body: CreateZone, request: Request):
        return service.create(
            request.state.principal, body.name, body.primary, body.recovery, body.ingestionMode
        )

    @router.put('/observability/zones/{id}', response_model=ObservabilityZone)
    def configure_zone(id: str, body: ConfigureZone, request: Request):
        return service.configure(request.state.principal, id, body.recovery,
                                 body.ingestionMode, body.expectedRevision,
                                 storage_recovery_only=body.storageRecoveryOnly,
                                 recovery_hold_id=body.recoveryHoldId,
                                 monitoring_proofs=body.monitoringHostProofs)

    hold_path = '/observability/zones/{id}/storage-recovery-hold'

    @router.put(hold_path)
    def hold_storage_recovery(id: str, body: RecoveryPlacement, request: Request, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return service.prepare_recovery_hold(request.state.principal, id, body.recovery, body.expectedRevision)

    @router.get(hold_path)
    def read_storage_recovery_hold(id: str, request: Request, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return service.recovery_hold(request.state.principal, id)

    @router.post(hold_path + '/{hold_id}/inspect-witness', status_code=202,
                 response_model=HeldInspectWitness, response_model_exclude={'authoritySha256'})
    def request_storage_inspection(id: str, hold_id: HoldId, body: RecoveryInspectRequest,
                                   request: Request, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return service.request_recovery_inspect(request.state.principal, id, hold_id, body)

    @router.post(hold_path + '/{hold_id}/inspect-witness/resume', status_code=202,
                 response_model=HeldInspectWitness, response_model_exclude={'authoritySha256'})
    def resume_storage_inspection(id: str, hold_id: HoldId, body: RecoveryInspectResume,
                                  request: Request, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return service.resume_recovery_inspect(request.state.principal, id, hold_id, body)

    @router.delete(hold_path + '/{hold_id}', status_code=204)
    def cancel_storage_recovery_hold(id: str, hold_id: HoldId, request: Request, expectedRevision: int = Query(ge=1)):
        service.cancel_recovery_hold(request.state.principal, id, hold_id, expectedRevision)
        return Response(status_code=204)

    @router.get("/observability/zones", response_model=list[ObservabilityZone])
    def list_zones(request: Request):
        zones = service.list(request.state.principal)
        grafana = getattr(request.app.state, "grafana", None)
        return [
            zone.model_copy(update={"grafanaPublicUrl": grafana.url})
            if grafana and zone.name == grafana.zone_name else zone
            for zone in zones
        ]

    @router.get(
        "/projects/{project_id}/observability-zone",
        response_model=ProjectObservabilityZone,
        response_model_exclude_unset=True,
    )
    def assignment(project_id: str, request: Request):
        result = service.assignment(request.state.principal, project_id)
        if result.zoneId is None:
            return result
        zone = service.repository.one(result.zoneId)
        grafana = getattr(request.app.state, "grafana", None)
        return result.model_copy(update={
            "zoneName": zone.name,
            "grafanaPublicUrl": grafana.url if grafana and zone.name == grafana.zone_name else None,
        })

    @router.put(
        "/projects/{project_id}/observability-zone",
        response_model=ProjectObservabilityZone,
        response_model_exclude_unset=True,
    )
    def assign(project_id: str, body: AssignZone, request: Request):
        return service.assign(request.state.principal, project_id, body.zoneId)

    @router.get(
        "/observability/zones/{zone_id}/deployments",
        response_model=list[ZoneDeployment],
    )
    def deployments(zone_id: str, request: Request):
        return service.deployments(request.state.principal, zone_id)

    @router.post(
        "/observability/zones/{zone_id}/deployments",
        response_model=list[ZoneDeployment],
    )
    def deploy(zone_id: str, request: Request):
        return service.deploy(request.state.principal, zone_id)

    @router.post(
        "/observability/zones/{zone_id}/deployments/{site}/retry",
        response_model=list[ZoneDeployment],
    )
    def retry(zone_id: str, site: str, request: Request, response: Response,
              body: RetryZoneDeployment | None = None):
        body = body or RetryZoneDeployment()
        operation_id = service.retry_operation(request.state.principal, zone_id, site,
            expected_generation=body.expectedGeneration,
            advance_beyond_fence=body.advanceBeyondFence)
        if body.advanceBeyondFence is not None:
            response.headers['X-Platform-Operation-Id'] = operation_id
        return service.deployments(request.state.principal, zone_id)

    @router.post(
        "/observability/zones/{zone_id}/deployments/{site}/grafana-credentials"
    )
    def grafana_credentials(
        zone_id: str, site: str, request: Request, response: Response
    ):
        response.headers["Cache-Control"] = "no-store"
        return service.grafana_credentials(request.state.principal, zone_id, site)

    @router.post(
        "/applications/{application_id}/environments/{environment_id}/services/{service_id}/observability-runtime",
        response_model=ObservabilityRuntime,
    )
    def runtime(
        application_id: str,
        environment_id: str,
        service_id: str,
        request: Request,
        response: Response,
    ):
        response.headers["Cache-Control"] = "no-store"
        provisioned = request.app.state.observability_workloads.create(
            request.state.principal, application_id, environment_id, service_id
        )
        return provisioned["runtime"]

    @router.post("/observability/zones/{zone_id}/journal-backups", status_code=202)
    def backup(
        zone_id: str,
        body: JournalBackupRequest,
        request: Request,
        idempotency_key: str = Header(min_length=1, max_length=128),
    ):
        return backups.backup(
            request.state.principal,
            zone_id,
            body.site,
            body.target,
            idempotency_key,
            include_history=body.includeHistory,
        )

    @router.get("/observability/zones/{zone_id}/journal-backups/{backup_id}")
    def backup_status(zone_id: str, backup_id: str, request: Request):
        return backups.status(request.state.principal, zone_id, backup_id)

    @router.post(
        "/observability/zones/{zone_id}/journal-backups/{backup_id}/restore",
        status_code=202,
    )
    def restore(
        zone_id: str,
        backup_id: str,
        body: JournalRestoreRequest,
        request: Request,
        idempotency_key: str = Header(min_length=1, max_length=128),
    ):
        return backups.restore(
            request.state.principal,
            zone_id,
            body.site,
            backup_id,
            idempotency_key,
            replace_history=body.replaceHistory,
        )

    @router.get("/observability/zones/{zone_id}/journal-backup-schedule")
    def backup_schedule(zone_id: str, request: Request):
        return schedules.status(request.state.principal, zone_id)

    @router.put("/observability/zones/{zone_id}/journal-backup-schedule")
    def configure_backup_schedule(
        zone_id: str, body: JournalBackupScheduleRequest, request: Request
    ):
        return schedules.configure(
            request.state.principal, zone_id, body.site, body.target, body.enabled
        )

    @router.post("/projects/{project_id}/observability/metrics")
    def read_metrics(
        project_id: str, body: MetricsQuery, request: Request, response: Response
    ):
        response.headers["Cache-Control"] = "no-store"
        return queries.execute(
            request.state.principal, project_id, "metrics", body.model_dump()
        )

    @router.post("/projects/{project_id}/observability/metrics/range")
    def read_metrics_range(
        project_id: str, body: MetricsRangeQuery, request: Request, response: Response
    ):
        response.headers["Cache-Control"] = "no-store"
        return queries.execute(
            request.state.principal, project_id, "metrics/range", body.model_dump()
        )

    @router.post("/projects/{project_id}/observability/logs")
    def read_logs(
        project_id: str, body: LogsQuery, request: Request, response: Response
    ):
        response.headers["Cache-Control"] = "no-store"
        return queries.execute(
            request.state.principal, project_id, "logs", body.model_dump()
        )

    @router.get("/projects/{project_id}/observability/traces/{trace_id}")
    def read_trace(
        project_id: str, trace_id: str, request: Request, response: Response
    ):
        response.headers["Cache-Control"] = "no-store"
        return queries.execute(
            request.state.principal, project_id, "traces/" + trace_id
        )

    @router.post("/observability/zones/{zone_id}/infrastructure/metrics")
    def infrastructure_metrics(
        zone_id: str, body: MetricsQuery, request: Request, response: Response
    ):
        response.headers["Cache-Control"] = "no-store"
        return queries.infrastructure(
            request.state.principal, zone_id, "metrics", body.model_dump()
        )

    @router.post("/observability/zones/{zone_id}/infrastructure/logs")
    def infrastructure_logs(
        zone_id: str, body: LogsQuery, request: Request, response: Response
    ):
        response.headers["Cache-Control"] = "no-store"
        return queries.infrastructure(
            request.state.principal, zone_id, "logs", body.model_dump()
        )

    @router.get(
        "/observability/zones/{zone_id}/collectors", response_model=list[HostCollector]
    )
    def host_collectors(zone_id: str, request: Request):
        return collectors.list(request.state.principal, zone_id)

    @router.put(
        "/observability/zones/{zone_id}/collectors/{vps_id}",
        response_model=HostCollector,
    )
    def configure_host_collector(
        zone_id: str, vps_id: str, body: ConfigureHostCollector, request: Request
    ):
        return collectors.configure(
            request.state.principal, zone_id, vps_id, body.enabled, body.generation
        )

    @router.post(
        "/applications/{application_id}/environments/{environment_id}/services/{service_id}/observability-identities",
        status_code=201,
    )
    def create_workload(
        application_id: str,
        environment_id: str,
        service_id: str,
        request: Request,
        response: Response,
    ):
        response.headers["Cache-Control"] = "no-store"
        return request.app.state.observability_workloads.create(
            request.state.principal, application_id, environment_id, service_id
        )

    @router.get(
        "/applications/{application_id}/observability-identities",
        response_model=list[ObservabilityWorkload],
    )
    def workloads(application_id: str, request: Request):
        return request.app.state.observability_workloads.list(
            request.state.principal, application_id
        )

    @router.delete(
        "/applications/{application_id}/observability-identities/{identity_id}",
        status_code=204,
    )
    def revoke_workload(application_id: str, identity_id: str, request: Request):
        request.app.state.observability_workloads.revoke(
            request.state.principal, application_id, identity_id
        )

    @router.post("/observability/workload-token", response_model=ObservabilityRuntime)
    def refresh_workload(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return request.app.state.observability_workloads.refresh(
            request.state.observability_workload
        )

    return router
