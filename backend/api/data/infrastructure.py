"""Infrastructure operations require explicit placement approval."""

from fastapi import APIRouter, Query, Request
from platform_backend.modules.data.models import (
    InfrastructureJob,
    DeploymentPlan,
    NodeAssignment,
    BackupTarget,
    BackupPolicy,
    BackupArtifact,
    ResourceGrant,
)
from platform_backend.modules.data.infrastructure import DecommissionBlocked
from platform_backend.api.common.security import error_response
from .routers import Revision, Key
from . import requests as inputs


def create_infrastructure_router(service):
    router = APIRouter(prefix="/api/v1", tags=["data-infrastructure"])
    from .postgres_ha import create_router as retained_ha_router
    router.include_router(retained_ha_router(service))

    @router.post("/data-clusters/{id}/relocations", response_model=InfrastructureJob, status_code=202)
    def relocate(id: str, body: inputs.RelocateData, request: Request, key: Key):
        return service.request_relocation(request.state.principal, id, body.model_dump(), key)

    @router.post("/backup-targets", response_model=BackupTarget, status_code=201)
    def target(body: inputs.CreateBackupTarget, request: Request):
        return service.target(request.state.principal, body.model_dump())

    @router.get("/backup-targets", response_model=list[BackupTarget])
    def targets(request: Request):
        return service.listing(request.state.principal, "targets")

    @router.post(
        "/data-clusters/{id}/placement-plans",
        response_model=DeploymentPlan,
        status_code=201,
    )
    def plan(id: str, body: inputs.PlanRequest, request: Request):
        return service.plan(request.state.principal, id, body.model_dump())

    @router.post(
        "/data-placement-plans/{id}/apply",
        response_model=InfrastructureJob,
        status_code=202,
    )
    def apply(
        id: str, body: inputs.ApplyPlan, request: Request, revision: Revision, key: Key
    ):
        return service.apply(request.state.principal, id, revision, body.specHash, key)

    @router.get("/data-nodes", response_model=list[NodeAssignment])
    def data_nodes(
        request: Request,
        vpsId: str | None = Query(default=None, min_length=1, max_length=128),
        clusterId: str | None = Query(default=None, min_length=1, max_length=128),
    ):
        return service.listing(
            request.state.principal, "nodes", clusterId, vps_id=vpsId
        )

    @router.get("/data-clusters/{id}/nodes", response_model=list[NodeAssignment])
    def nodes(id: str, request: Request):
        return service.listing(request.state.principal, "nodes", id)

    @router.put("/data-clusters/{id}/backup-policy", response_model=BackupPolicy)
    def policy(id: str, body: inputs.SetBackupPolicy, request: Request):
        return service.set_policy(request.state.principal, id, body.model_dump())

    @router.get("/data-clusters/{id}/backup-policy", response_model=list[BackupPolicy])
    def policies(id: str, request: Request):
        return service.listing(request.state.principal, "policies", id)

    @router.get("/data-clusters/{id}/backups", response_model=list[BackupArtifact])
    def backups(id: str, request: Request):
        return service.listing(request.state.principal, "backups", id)

    @router.post(
        "/data-clusters/{id}/backups", response_model=InfrastructureJob, status_code=202
    )
    def backup(id: str, request: Request, key: Key):
        return service.request(request.state.principal, id, "backup", {}, key)

    @router.post(
        "/backups/{id}/restore-plans", response_model=DeploymentPlan, status_code=201
    )
    def restore(id: str, body: inputs.RestorePlan, request: Request):
        request.state.principal.require("data.restore")
        values = body.placement.model_dump()
        values["restoreBackupId"] = id
        return service.plan(request.state.principal, body.targetClusterId, values)

    @router.post(
        "/data-clusters/{id}/checks", response_model=InfrastructureJob, status_code=202
    )
    def observe(id: str, request: Request, key: Key):
        return service.request(request.state.principal, id, "observe", {}, key)

    @router.post(
        "/data-clusters/{id}/stop", response_model=InfrastructureJob, status_code=202
    )
    def stop(id: str, request: Request, key: Key):
        return service.request(request.state.principal, id, "stop", {}, key)

    @router.post(
        "/data-resources/{id}/provision",
        response_model=InfrastructureJob,
        status_code=202,
    )
    def provision(id: str, request: Request, key: Key):
        resource = service.data.get(request.state.principal, "resources", id)
        return service.request(
            request.state.principal,
            resource.clusterId,
            "provision-resource",
            {"resourceId": id},
            key,
        )

    @router.post("/data-resources/{id}/grants", status_code=202)
    def grant(id: str, body: inputs.CreateGrant, request: Request, key: Key):
        model, job = service.grant(
            request.state.principal, id, body.name, body.access, key
        )
        return {"grant": model, "job": job}

    @router.get("/data-grants", response_model=list[ResourceGrant])
    def grants(request: Request):
        return service.listing(request.state.principal, "grants")

    @router.delete(
        "/data-grants/{id}", response_model=InfrastructureJob, status_code=202
    )
    def revoke(id: str, request: Request, key: Key):
        return service.revoke(request.state.principal, id, key)

    @router.post(
        "/data-infra-jobs/{id}/resume",
        response_model=InfrastructureJob,
        status_code=202,
    )
    def resume(id: str, request: Request):
        return service.resume(request.state.principal, id)

    @router.get("/data-infra-jobs/{id}", response_model=InfrastructureJob)
    def job(id: str, request: Request):
        return service.job(request.state.principal, id)

    @router.post(
        "/data-clusters/{id}/start", response_model=InfrastructureJob, status_code=202
    )
    def start(id: str, request: Request, key: Key):
        return service.request(request.state.principal, id, "start", {}, key)

    @router.post(
        "/data-clusters/{id}/decommission",
        response_model=InfrastructureJob,
        status_code=202,
    )
    def decommission(
        id: str,
        body: inputs.Decommission,
        request: Request,
        revision: Revision,
        key: Key,
    ):
        try:
            return service.decommission(
                request.state.principal,
                id,
                revision,
                body.confirmName,
                body.deleteData,
                key,
            )
        except DecommissionBlocked as exc:
            return error_response(exc, operation_id=exc.operation_id)

    @router.delete("/backup-targets/{id}", response_model=BackupTarget)
    def archive_target(id: str, request: Request, revision: Revision):
        return service.archive_target(request.state.principal, id, revision)

    @router.post(
        "/backups/{id}/copies", response_model=InfrastructureJob, status_code=202
    )
    def copy(id: str, body: inputs.BackupCopy, request: Request, key: Key):
        return service.backup_action(
            request.state.principal, id, "copy-backup", body.model_dump(), key
        )

    @router.delete(
        "/backups/{id}/copies", response_model=InfrastructureJob, status_code=202
    )
    def delete_copy(id: str, body: inputs.BackupCopy, request: Request, key: Key):
        return service.backup_action(
            request.state.principal, id, "delete-backup-copy", body.model_dump(), key
        )

    @router.get("/data-placement-plans/{id}", response_model=DeploymentPlan)
    def get_plan(id: str, request: Request):
        return service.get(request.state.principal, "plans", id)

    @router.get("/backup-targets/{id}", response_model=BackupTarget)
    def get_target(id: str, request: Request):
        return service.get(request.state.principal, "targets", id)

    @router.get("/backups/{id}", response_model=BackupArtifact)
    def get_backup(id: str, request: Request):
        return service.get(request.state.principal, "backups", id)

    @router.post("/data-infra-jobs/{id}/cancel", response_model=InfrastructureJob)
    def cancel(id: str, request: Request):
        return service.cancel(request.state.principal, id)

    @router.post("/data-infra-jobs/{id}/resolve", response_model=InfrastructureJob)
    def resolve(id: str, body: inputs.ResolveInfrastructure, request: Request):
        return service.resolve(request.state.principal, id, body.confirmName)

    return router
