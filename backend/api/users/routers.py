"""Administrative identity HTTP interface; permission checks live in the module."""

from fastapi import APIRouter, Request
from .requests import Invitation, CreateUser, UpdateUser, RoleInput, MembershipInput
from platform_backend.modules.identity.service import PERMISSIONS


def create_router(identity):
    router = APIRouter(prefix="/api/v1", tags=["identity"])

    @router.get("/users")
    def users(request: Request):
        return identity.accounts.users(request.state.principal)

    @router.get("/users/{id}")
    def user(id: str, request: Request):
        return identity.accounts.user(request.state.principal, id)

    @router.post("/users", status_code=201)
    def create_user(body: CreateUser, request: Request):
        return identity.accounts.create_user(
            request.state.principal, body.email, body.name
        )

    @router.patch("/users/{id}")
    def update_user(id: str, body: UpdateUser, request: Request):
        return identity.accounts.change_user(
            request.state.principal, id, body.model_dump(exclude_none=True)
        )

    @router.get("/permissions")
    def permissions(request: Request):
        request.state.principal.require("identity.roles.read")
        return [
            {"key": key, "scopeTypes": scopes} for key, scopes in PERMISSIONS.items()
        ]

    @router.get("/roles")
    def roles(request: Request):
        return identity.accounts.roles(request.state.principal)

    @router.post("/roles", status_code=201)
    def create_role(body: RoleInput, request: Request):
        return identity.accounts.put_role(
            request.state.principal,
            body.key,
            body.name,
            body.description,
            body.permissions,
            body.scopeTypes,
        )

    @router.put("/roles/{id}")
    def update_role(id: str, body: RoleInput, request: Request):
        return identity.accounts.put_role(
            request.state.principal,
            body.key,
            body.name,
            body.description,
            body.permissions,
            body.scopeTypes,
            id,
        )

    @router.delete("/roles/{id}", status_code=204)
    def delete_role(id: str, request: Request):
        identity.accounts.delete_role(request.state.principal, id)

    @router.get("/memberships")
    def memberships(request: Request, userId: str | None = None):
        return identity.accounts.memberships(request.state.principal, userId)

    @router.post("/memberships", status_code=201)
    def grant(body: MembershipInput, request: Request):
        return identity.accounts.grant(
            request.state.principal, body.userId, body.model_dump(exclude={"userId"})
        )

    @router.put("/memberships/{id}")
    def change_grant(id: str, body: MembershipInput, request: Request):
        return identity.accounts.grant(
            request.state.principal,
            body.userId,
            body.model_dump(exclude={"userId"}),
            id,
        )

    @router.delete("/memberships/{id}", status_code=204)
    def revoke(id: str, request: Request):
        identity.accounts.revoke_grant(request.state.principal, id)

    @router.post("/invitations", status_code=201)
    def invite(body: Invitation, request: Request):
        return identity.accounts.invite(
            request.state.principal,
            body.email,
            body.userId,
            [g.model_dump() for g in body.memberships],
            body.delivery,
            body.purpose,
        )

    @router.get("/invitations")
    def invitations(request: Request):
        return identity.accounts.invitations(request.state.principal)

    @router.delete("/invitations/{id}", status_code=204)
    def revoke_invitation(id: str, request: Request):
        identity.accounts.revoke_invitation(request.state.principal, id)

    @router.get("/identity/audit-events")
    def audit(request: Request):
        return identity.audit(request.state.principal)

    return router
