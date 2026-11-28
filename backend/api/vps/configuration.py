"Real configuration history, agent observations and route management for VPS UI."

from platform_backend.modules.vps import service, repository
from platform_backend.api.vps.requests import HostSettings, Empty

import json
from typing import Annotated
from datetime import datetime, timezone
from fastapi import Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from platform_backend.modules.vps import service as state
from platform_backend.modules.vps.models import HostConfigurationView
from platform_backend.api.vps.responses import ConfigurationHistory


def stamp(value):
    return (
        datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
    )


def install_vps_state_routes(app, store, auth, operation, envelope):
    deps = [Depends(auth)]

    def host(id):
        return service.require_host(store, id)

    def active(id):
        return service.active_host(store, id)

    def proxy(id, path):
        return service.agent_request(store, id, "GET", path)

    @app.get("/api/v1/vps/{id}/agent/control-routes",dependencies=deps,tags=["vps-state"])
    def control_pool(id:str,request:Request):
        from platform_backend.api.common.security import authenticated
        from platform_backend.modules.vps.control_routes import public_pool
        authenticated(request).require("vps.agent.manage")
        host(id)
        return JSONResponse(public_pool(store,id),headers={"Cache-Control":"no-store"})

    from platform_backend.modules.vps.control_routes import ControlPool
    @app.put("/api/v1/vps/{id}/agent/control-routes",dependencies=deps,tags=["vps-state"])
    def set_control_pool(id:str,request:Request,body:ControlPool,if_match:Annotated[str,Header()]):
        import re
        from platform_backend.api.common.security import authenticated
        from platform_backend.modules.vps.control_routes import configure_pool
        if not re.fullmatch(r'"?[0-9]{1,19}"?',if_match) or if_match.startswith('"')!=if_match.endswith('"'):
            raise HTTPException(422,"If-Match requires the current control pool revision")
        return JSONResponse(configure_pool(store,authenticated(request),id,body,int(if_match.strip('"'))),headers={"Cache-Control":"no-store"})

    from platform_backend.modules.vps.control_delivery import ProvisionControl,ControlDelivery

    def control_delivery():return ControlDelivery(store,app.state.secrets)

    def control_revision(value):
        import re
        if not re.fullmatch(r'"?[0-9]{1,19}"?',value) or value.startswith('"')!=value.endswith('"'):
            raise HTTPException(422,"If-Match requires the current control delivery revision")
        return int(value.strip('"'))

    @app.get("/api/v1/vps/{id}/agent/control-routes/{route}/delivery",dependencies=deps,tags=["vps-state"])
    def control_delivery_status(id:str,route:str,request:Request):
        from platform_backend.api.common.security import authenticated
        return JSONResponse(control_delivery().get(authenticated(request),id,route),headers={"Cache-Control":"no-store"})

    @app.post("/api/v1/vps/{id}/agent/control-routes/{route}/deliveries",dependencies=deps,tags=["vps-state"],status_code=202)
    def provision_control(id:str,route:str,request:Request,body:ProvisionControl,
        if_match:Annotated[str,Header()],idempotency_key:Annotated[str,Header(min_length=1,max_length=128)]):
        from platform_backend.api.common.security import authenticated
        return JSONResponse(control_delivery().issue(authenticated(request),id,route,body,control_revision(if_match),idempotency_key),
            status_code=202,headers={"Cache-Control":"no-store"})

    @app.get("/api/v1/vps/{id}/agent/control-routes/{route}/installers/{node}",dependencies=deps,tags=["vps-state"])
    def export_control(id:str,route:str,node:str,request:Request,revision:int=Query(ge=1)):
        from platform_backend.api.common.security import authenticated
        artifact=control_delivery().export(authenticated(request),id,route,revision,node)
        return Response(content=artifact.content,media_type="application/octet-stream",headers={
            "Cache-Control":"no-store","Pragma":"no-cache","X-Content-Type-Options":"nosniff",
            "Referrer-Policy":"no-referrer","Content-Security-Policy":"default-src 'none'",
            "Content-Disposition":'attachment; filename="vpn-control-'+artifact.node_id+'.sh"',
            "X-Artifact-SHA256":artifact.sha256,"X-Control-Delivery-Revision":str(artifact.revision)})

    from platform_backend.modules.vps.enrollment import InitialHostKey, Preparation

    @app.post("/api/v1/vps/{id}/enrollment/host-key", dependencies=deps, tags=["vps-state"])
    def initial_host_key(id: str, request: Request, body: InitialHostKey,
                         if_match: Annotated[str, Header()]):
        from platform_backend.api.common.security import authenticated
        from platform_backend.modules.vps.enrollment import confirm_initial_host_key
        return JSONResponse(confirm_initial_host_key(store, authenticated(request), id, body, if_match),
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/vps/{id}/enrollment/prepare",dependencies=deps,tags=["vps-state"],status_code=202)
    def prepare_enrollment(id:str,request:Request,idempotency_key:Annotated[str,Header(min_length=1,max_length=128)],
                           body:Preparation|Empty|None=None):
        from platform_backend.api.common.security import authenticated
        from platform_backend.modules.vps.enrollment import request_preparation
        job=request_preparation(store,authenticated(request),id,idempotency_key,
                                body.model_dump(mode='json') if isinstance(body,Preparation) else None)
        return JSONResponse(envelope("operations",[operation(job)],True),status_code=202,headers={"Cache-Control":"no-store"})

    @app.post("/api/v1/vps/{id}/enrollment/confirm", dependencies=deps, tags=["vps-state"], status_code=202)
    def confirm_enrollment(id: str, request: Request,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
        from platform_backend.api.common.security import authenticated
        from platform_backend.modules.vps.enrollment import request_confirmation
        job = request_confirmation(store, authenticated(request), id, idempotency_key)
        return JSONResponse(envelope("operations", [operation(job)], True), status_code=202,
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/vps/{id}/enrollment",dependencies=deps,tags=["vps-state"])
    def enrollment(id:str,request:Request):
        from platform_backend.api.common.security import authenticated
        from platform_backend.modules.vps.enrollment import export_enrollment
        artifact=export_enrollment(store,authenticated(request),id)
        return Response(content=artifact.content,media_type="application/octet-stream",headers={
            "Cache-Control":"no-store","Pragma":"no-cache","X-Content-Type-Options":"nosniff",
            "Referrer-Policy":"no-referrer","Content-Security-Policy":"default-src 'none'",
            "Content-Disposition":'attachment; filename="platform-enroll-'+artifact.host_id+'.sh"',
            "X-Artifact-SHA256":artifact.sha256,"X-Configuration-Generation":str(artifact.generation)})

    @app.get(
        "/api/v1/vps/{id}/configuration",
        dependencies=deps,
        tags=["vps-state"],
        response_model=HostConfigurationView,
    )
    def configuration(id: str):
        host(id)
        agent = state.ensure_agent(store, id)
        latest = repository.latest_config(store, id)
        public = (
            None
            if latest is None
            else {
                "id": latest["id"],
                "generation": latest["generation"],
                "spec": state.configuration_projection(store, latest),
                "createdAt": latest["created_at"],
            }
        )
        return {
            "vpsId": id,
            "revision": agent["revision"],
            "desiredGeneration": agent["desired_generation"],
            "appliedGeneration": agent["applied_generation"],
            "desired": public,
            "agent": state.public_agent(agent),
        }

    @app.get(
        "/api/v1/vps/{id}/configuration-versions",
        dependencies=deps,
        tags=["vps-state"],
        response_model=ConfigurationHistory,
    )
    def history(id: str, limit: int = Query(50, ge=1, le=100)):
        host(id)
        rows = repository.configuration_records(store, id, limit)
        return {
            "items": [
                {
                    "id": r["id"],
                    "generation": r["generation"],
                    "spec": state.configuration_projection(store, r),
                    "createdAt": stamp(r["created_at"]),
                }
                for r in rows
            ]
        }

    @app.put(
        "/api/v1/vps/{id}/configuration",
        dependencies=deps,
        tags=["vps-state"],
        status_code=202,
    )
    def set_configuration(
        id: str,
        body: HostSettings,
        if_match: Annotated[str, Header()],
        idempotency_key: Annotated[str, Header(min_length=1)],
    ):
        job = service.request_configuration(
            store, id, body.model_dump(), if_match, idempotency_key
        )
        return JSONResponse(
            envelope("operations", [operation(job)], True), status_code=202
        )

    @app.get(
        "/api/v1/vps/{id}/observation-history", dependencies=deps, tags=["vps-state"]
    )
    def observations(id: str, limit: int = Query(50, ge=1, le=100)):
        host(id)
        rows = repository.observation_records(store, id, limit)
        return {
            "items": [
                {
                    "id": r["id"],
                    "receivedAt": stamp(r["received_at"]),
                    "observation": json.loads(r["payload"]),
                }
                for r in rows
            ]
        }

    @app.get("/api/v1/vps/{id}/audit-events", dependencies=deps, tags=["vps-state"])
    def audit(id: str, limit: int = Query(50, ge=1, le=100)):
        host(id)
        rows = repository.audit_records(store, id, limit)
        return {
            "items": [
                {
                    "id": r["id"],
                    "action": r["action"],
                    "operationId": r["operation_id"],
                    "createdAt": stamp(r["created_at"]),
                    "details": json.loads(r["details"]),
                }
                for r in rows
            ]
        }

    @app.get("/api/v1/operations/{id}/steps", dependencies=deps, tags=["vps-state"])
    def steps(id: str):
        if not store.get_job(id):
            raise HTTPException(404, "Operation not found")
        rows = repository.step_records(store, id, deterministic=False)
        return {
            "items": [
                {
                    "id": r["id"],
                    "key": r["step_key"],
                    "status": r["status"],
                    "attempt": r["attempt"],
                    "createdAt": stamp(r["created_at"]),
                    "details": json.loads(r["details"]),
                }
                for r in rows
            ]
        }

    @app.get("/api/v1/vps/{id}/routes", dependencies=deps, tags=["ingress"])
    def routes(id: str):
        return proxy(id, "/v1/ingress/routes")

    @app.get(
        "/api/v1/vps/{id}/configuration/status", dependencies=deps, tags=["vps-state"]
    )
    def configuration_status(id: str):
        return proxy(id, "/v1/configuration")
