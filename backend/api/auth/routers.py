"""Cookie sessions for the SPA. Public signup does not exist."""

from fastapi import APIRouter, Request, Response
from .requests import (
    Login,
    AcceptInvitation,
    ChangePassword,
    LinkTelegram,
    UnlinkTelegram,
)

COOKIE = "platform_session"


def create_router(identity, settings):
    router = APIRouter(prefix="/api/v1", tags=["auth"])

    @router.post("/auth/login")
    def login(body: Login, request: Request, response: Response):
        token, result = identity.sessions.login(
            body.login, body.password.get_secret_value(), request.client.host
        )
        response.set_cookie(
            COOKIE,
            token,
            max_age=settings.session_seconds,
            httponly=True,
            secure=settings.secure_cookies,
            samesite="lax",
            path="/api/v1",
        )
        response.headers["Cache-Control"] = "no-store"
        return result

    @router.post("/auth/invitations/accept", status_code=201)
    def accept_invitation(body: AcceptInvitation):
        return identity.accounts.accept(
            body.token.get_secret_value(),
            body.password.get_secret_value(),
            body.name,
            body.login,
            body.email,
        )

    @router.get("/session")
    @router.get("/bootstrap")
    def session(request: Request):
        result = getattr(request.state, "session_view", None)
        if result is None:
            result = identity.sessions.view(request.cookies.get(COOKIE, ""))
        result["integrations"] = {
            "telegramEnabled": bool(settings.telegram_bot_token),
            "telegramBotName": settings.telegram_bot_name,
        }
        return result

    @router.delete("/session", status_code=204)
    def logout(request: Request, response: Response):
        identity.sessions.revoke(
            request.state.principal, request.state.principal.session_id
        )
        response.delete_cookie(
            COOKIE,
            path="/api/v1",
            secure=settings.secure_cookies,
            httponly=True,
            samesite="lax",
        )

    @router.get("/me/sessions")
    def sessions(request: Request):
        return identity.sessions.list(request.state.principal)

    @router.delete("/me/sessions/{id}", status_code=204)
    def revoke_session(id: str, request: Request):
        identity.sessions.revoke(request.state.principal, id)

    @router.post("/me/password", status_code=204)
    def password(body: ChangePassword, request: Request, response: Response):
        identity.sessions.password(
            request.state.principal,
            body.currentPassword.get_secret_value(),
            body.newPassword.get_secret_value(),
        )
        response.delete_cookie(COOKIE, path="/api/v1")

    @router.post("/me/telegram")
    def telegram(body: LinkTelegram, request: Request):
        return identity.accounts.telegram(
            request.state.principal,
            body.currentPassword.get_secret_value(),
            body.telegram.model_dump(exclude_none=True),
        )

    @router.delete("/me/telegram")
    def unlink_telegram(body: UnlinkTelegram, request: Request):
        return identity.accounts.telegram(
            request.state.principal, body.currentPassword.get_secret_value()
        )

    return router
