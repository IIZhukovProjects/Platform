"""OIDC browser handoff, token endpoints and administrator client registration."""

import base64
import binascii
from typing import Annotated
from urllib.parse import urlencode, unquote_plus

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field, field_validator
from starlette.concurrency import run_in_threadpool

from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.oidc import (
    CLIENTS,
    FLOW,
    OAuthError,
    validate_redirect,
)

from platform_backend.api.common.oauth import form_data

AUTHORIZE = FLOW + "/authorize"
TOKEN = FLOW + "/token"
USERINFO = FLOW + "/userinfo"
PUBLIC_ROUTES = {
    AUTHORIZE,
    TOKEN,
    USERINFO,
    FLOW + "/.well-known/openid-configuration",
    FLOW + "/jwks",
}


class ClientRegistration(BaseModel):
    client_id: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
    redirect_uri: str
    admins_only: bool = False

    @field_validator("redirect_uri")
    @classmethod
    def https_callback(cls, uri):
        return validate_redirect(uri)


def failure(exc):
    headers = {"Cache-Control": "no-store"}
    if exc.code == "invalid_client":
        headers["WWW-Authenticate"] = "Basic"
    elif exc.code == "invalid_token":
        headers["WWW-Authenticate"] = 'Bearer error="invalid_token"'
    return JSONResponse({"error": exc.code}, status_code=exc.status, headers=headers)


def client_credentials(request, form):
    authorization = request.headers.get("authorization")
    if authorization is None:
        return form.get("client_id", ""), form.get("client_secret", "")
    try:
        if not authorization.startswith("Basic ") or "client_secret" in form:
            raise ValueError()
        encoded = authorization.removeprefix("Basic ")
        client_id, secret = (
            base64.b64decode(encoded, validate=True).decode().split(":", 1)
        )
        client_id = unquote_plus(client_id)
        if form.get("client_id", client_id) != client_id:
            raise ValueError()
        return client_id, unquote_plus(secret)
    except (ValueError, UnicodeError, binascii.Error):
        raise OAuthError("invalid_client", 401) from None


def create_router(oidc, public_url):
    router = APIRouter(tags=["oidc"])

    @router.get(FLOW + "/.well-known/openid-configuration")
    def discovery():
        return oidc.discovery()

    @router.get(FLOW + "/jwks")
    def jwks():
        return oidc.jwks()

    @router.get(AUTHORIZE)
    def authorize(request: Request):
        query = dict(request.query_params)
        try:
            if len(request.query_params.multi_items()) != len(query):
                raise OAuthError("invalid_request")
            client, scope = oidc.validate_request(query)
            try:
                callback = oidc.authorize(
                    request.cookies.get("platform_session", ""), query, client, scope
                )
            except DomainError as exc:
                if exc.code != "unauthenticated":
                    raise
                resume = AUTHORIZE + "?" + urlencode(query)
                callback = public_url + "/login?" + urlencode({"oidcResume": resume})
            return RedirectResponse(callback, 303)
        except OAuthError as exc:
            return failure(exc)

    @router.post(TOKEN)
    async def exchange(request: Request):
        try:
            fields = await form_data(request)
            form = dict(fields)
            if len(form) != len(fields):
                raise OAuthError("invalid_request")
            return await run_in_threadpool(
                oidc.exchange, *client_credentials(request, form), form
            )
        except OAuthError as exc:
            return failure(exc)
        except DomainError:
            return failure(OAuthError("invalid_request"))

    @router.get(USERINFO)
    @router.post(USERINFO)
    def userinfo(request: Request):
        try:
            return oidc.userinfo(request.headers.get("authorization", ""))
        except OAuthError as exc:
            return failure(exc)

    def require_admin(request):
        if not request.state.principal.admin:
            raise DomainError("forbidden", "Only administrators manage OAuth clients")

    @router.get(CLIENTS)
    def list_clients(request: Request):
        require_admin(request)
        return oidc.list()

    @router.post(CLIENTS, status_code=201)
    def register(body: ClientRegistration, request: Request, response: Response):
        require_admin(request)
        response.headers["Cache-Control"] = "no-store"
        return oidc.register(
            request.state.principal, body.client_id, body.redirect_uri, body.admins_only
        )

    @router.delete(CLIENTS + "/{client_id}", status_code=204)
    def disable(client_id: str, request: Request):
        require_admin(request)
        oidc.disable(client_id)
        return Response(status_code=204)

    return router
