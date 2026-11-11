"""User-owned WireGuard devices; no private client keys cross the API."""

from fastapi import APIRouter, Request
from platform_backend.modules.network.models import AuditEvent, Connection, Device

from .requests import RegisterDevice


def create_router(service):
    router = APIRouter(prefix="/api/v1", tags=["vpn"])

    @router.post("/me/vpn/devices", response_model=Connection, status_code=201)
    def register(body: RegisterDevice, request: Request):
        return service.register(request.state.principal, body.name, body.publicKey)

    @router.get("/me/vpn/devices", response_model=list[Device])
    def devices(request: Request):
        return service.listing(request.state.principal)

    @router.delete("/me/vpn/devices/{id}", status_code=204)
    def revoke(id: str, request: Request):
        service.revoke(request.state.principal, id)

    @router.get("/me/vpn/audit-events", response_model=list[AuditEvent])
    def own_audit(request: Request):
        return service.audit_events(request.state.principal)

    @router.get("/vpn/audit-events", response_model=list[AuditEvent])
    def audit(request: Request):
        return service.audit_events(request.state.principal, all_users=True)

    return router
