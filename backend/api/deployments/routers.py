"""Delivery routes inside the existing application and environment resources."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response
from platform_backend.api.common.security import authenticated
from platform_backend.common.models import Model
from platform_backend.modules.delivery import project_lifecycle
from platform_backend.modules.delivery.contracts import Plan, TargetSettings
from pydantic import Field

Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]


class Configuration(Model):
    expectedRevision: int = Field(ge=0)
    configuration: TargetSettings


class PlanRequest(Model):
    releaseId: str
    rollback: bool = False
    schemaCompatible: bool = False


class Confirmation(Model):
    planId: str


class RelocationRequest(Model):
    hosts: list[str] = Field(min_length=1, max_length=32)
    expectedRevision: int = Field(ge=0)


class UndeploymentRequest(Model):
    expectedRevision: int = Field(ge=0)
    deploymentId: str = Field(min_length=1, max_length=128)


class SuspensionPlanRequest(Model):
    expectedRevision: int = Field(ge=0)


class ResumptionRequest(SuspensionPlanRequest):
    suspensionId: str = Field(min_length=1, max_length=128)


class ProjectLifecycleRequest(Model):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProjectSuspensionRequest(ProjectLifecycleRequest):
    plans: dict[str, str]


def create_router(service):
    router = APIRouter(prefix="/api/v1/applications/{application}", tags=["delivery"])
    Actor = Annotated[object, Depends(authenticated)]

    @router.get("/delivery")
    def listing(application: str, actor: Actor):
        return service.listing(actor, application)

    @router.get("/delivery/operations/{identity}")
    def operation(application: str, identity: str, actor: Actor):
        return service.operation(actor, application, identity)

    @router.get("/delivery/operations/{identity}/steps/{step}/logs")
    def step_logs(application: str, identity: str, step: str, actor: Actor,
                  cursor: str | None = Query(None, max_length=1024),
                  limit: int = Query(65536, ge=1, le=65536)):
        from platform_backend.modules.delivery.step_logs import page
        operation = service.operation(actor, application, identity)
        return page(service.repository.engine, operation, step, cursor, limit)

    @router.post("/delivery/operations/{identity}/cancel")
    def cancel_failed(application: str, identity: str, actor: Actor, response: Response):
        result = service.cancel_failed(actor, application, identity)
        response.headers["X-Platform-Operation-Id"] = result["id"]
        return result

    @router.post("/delivery/operations/{identity}/recovery", status_code=202)
    def recover(application: str, identity: str, actor: Actor, key: Key):
        return service.recover(actor, application, identity, key)

    @router.post("/builds", status_code=202)
    def build(application: str, actor: Actor, key: Key):
        return service.enqueue_build(actor, application, key)

    @router.put("/environments/{environment}/delivery-configuration")
    def configure(
        application: str, environment: str, body: Configuration, actor: Actor
    ):
        return service.configure(
            actor, application, environment, body.configuration, body.expectedRevision
        )

    @router.post("/environments/{environment}/deployment-plans", status_code=201)
    def plan(application: str, environment: str, body: PlanRequest, actor: Actor):
        return service.plan(
            actor,
            application,
            environment,
            body.releaseId,
            body.rollback,
            body.schemaCompatible,
        )

    @router.post("/environments/{environment}/deployments", status_code=202)
    def deploy(
        application: str, environment: str, body: Confirmation, actor: Actor, key: Key
    ):
        return service.confirm(actor, application, environment, body.planId, key)

    @router.post("/environments/{environment}/reconciliation", status_code=202)
    def reconcile(application: str, environment: str, actor: Actor, key: Key):
        return service.reconcile(actor, application, environment, key)

    @router.post("/environments/{environment}/undeployments", status_code=202)
    def undeploy(application: str, environment: str, body: UndeploymentRequest, actor: Actor, key: Key):
        from platform_backend.modules.delivery.undeploy import enqueue
        return enqueue(service, actor, application, environment, body.expectedRevision, body.deploymentId, key)

    @router.post("/undeployments/{identity}/resume", status_code=202)
    def resume_undeploy(application: str, identity: str, actor: Actor):
        from platform_backend.modules.delivery.undeploy import resume
        return resume(service, actor, application, identity)

    @router.post("/environments/{environment}/suspension-plans", status_code=201)
    def suspension_plan(application: str, environment: str, body: SuspensionPlanRequest, actor: Actor):
        from platform_backend.modules.delivery.suspension import plan
        return plan(service, actor, application, environment, body.expectedRevision)

    @router.post("/environments/{environment}/suspensions", status_code=202)
    def suspension(application: str, environment: str, body: Confirmation, actor: Actor, key: Key):
        from platform_backend.modules.delivery.suspension import suspend
        return suspend(service, actor, application, environment, body.planId, key)

    @router.post("/environments/{environment}/resumptions", status_code=202)
    def resumption(application: str, environment: str, body: ResumptionRequest, actor: Actor, key: Key):
        from platform_backend.modules.delivery.suspension import resume
        return resume(service, actor, application, environment, body.expectedRevision, body.suspensionId, key)

    @router.post("/suspensions/{identity}/retry", status_code=202)
    def retry_suspension(application: str, identity: str, actor: Actor):
        from platform_backend.modules.delivery.suspension import retry
        return retry(service, actor, application, identity)

    @router.post("/environments/{environment}/relocation-plans", status_code=201)
    def relocation_plan(application: str, environment: str, body: RelocationRequest, actor: Actor) -> Plan:
        return service.relocation_plan(actor, application, environment, body.hosts, body.expectedRevision)

    @router.get("/environments/{environment}/relocation-plans/{identity}")
    def relocation_plan_detail(application: str, environment: str, identity: str, actor: Actor) -> Plan:
        return service.relocation_plan_detail(actor, application, environment, identity)

    @router.post("/environments/{environment}/relocations", status_code=202)
    def relocate(application: str, environment: str, body: Confirmation, actor: Actor, key: Key):
        return service.confirm(actor, application, environment, body.planId, key, kind="relocate")

    root = APIRouter(tags=['delivery'])

    @root.get('/api/v1/application-workflow-capabilities')
    def workflow_capabilities(actor: Actor):
        return {"contractVersion": 1, "undeployment": {"supported": True, "resumable": True, "retainsData": True,
                "adminOnly": True, "allowed": actor.admin},
                "suspension": {"supported": True, "mode": "warm", "requiresS3Backup": False, "backupDestinationKinds": ["vps", "s3"],
                               "retainsVolumes": True, "adminOnly": True, "allowed": actor.admin},
                "secretDeclaration": "environment.services.<service>.environment.<variable>.secretRef.id"}

    @root.get('/api/v1/deployments')
    def overview(actor: Actor, projectId: str | None = None,
                 applicationId: str | None = None, vpsId: str | None = None):
        return service.overview(actor, projectId, applicationId, vpsId)

    @root.get("/api/v1/project-delivery-activity")
    def project_activity(actor: Actor):
        return project_lifecycle.active_projects(service, actor)

    @root.get("/api/v1/projects/{id}/delivery-lifecycle")
    def project_status(id: str, actor: Actor):
        return project_lifecycle.status(service, actor, id)

    @root.post("/api/v1/projects/{id}/delivery-lifecycle/suspension-plan", status_code=201)
    def project_suspension_plan(id: str, body: ProjectLifecycleRequest, actor: Actor):
        return project_lifecycle.preview(service, actor, id, body.revision)

    @root.post("/api/v1/projects/{id}/delivery-lifecycle/suspensions", status_code=202)
    def project_suspend(id: str, body: ProjectSuspensionRequest, actor: Actor, key: Key):
        return project_lifecycle.submit(service, actor, id, "suspend", body.revision, key, body.plans)

    @root.post("/api/v1/projects/{id}/delivery-lifecycle/resumptions", status_code=202)
    def project_resume(id: str, body: ProjectLifecycleRequest, actor: Actor, key: Key):
        return project_lifecycle.submit(service, actor, id, "resume", body.revision, key)

    root.include_router(router)
    return root
