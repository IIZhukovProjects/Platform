"""Browser OAuth handoff and an authenticated Grafana datasource boundary."""

import base64
import binascii
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.grafana import FLOW
from platform_backend.modules.observability.grafana import DATASOURCES, INFRASTRUCTURE
from platform_backend.modules.observability.otlp_gateway import INFRASTRUCTURE_SCOPE, query_media_type

BROWSER_AUTH = {FLOW + "/authorize", FLOW + "/launch"}
TOKEN = FLOW + "/token"
USERINFO = FLOW + "/userinfo"


async def form_data(request):
    if request.headers.get("content-type", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
        raise DomainError("invalid_input", "Expected a form-encoded request")
    body = bytearray()
    async for piece in request.stream():
        body.extend(piece)
        if len(body) > 8192:
            raise DomainError("invalid_input", "Request is too large")
    try:
        return parse_qsl(body.decode(), max_num_fields=20, keep_blank_values=True)
    except (ValueError, UnicodeError) as exc:
        raise DomainError("invalid_input", "Invalid encoded request") from exc


def browser_login(grafana, path):
    return RedirectResponse(grafana.platform_url + "/login?" + urlencode({"grafanaResume": path}), 303)


def create_router(grafana, identity, queries):
    router = APIRouter(tags=["grafana"])

    def principal(request):
        token = request.cookies.get("platform_session", "")
        try:
            return identity.sessions.authenticate(token)
        except DomainError as exc:
            if exc.code != "unauthenticated":
                raise
            return None

    @router.get(FLOW + "/launch")
    def launch(request: Request):
        actor = principal(request)
        if actor is None:
            return browser_login(grafana, FLOW + "/launch")
        grafana.sync(actor)
        return RedirectResponse(grafana.url + "/login/generic_oauth", 303)

    @router.get(FLOW + "/authorize")
    def authorize(request: Request):
        query = grafana.oauth.validate_authorization(request.query_params)
        actor = principal(request)
        if actor is None:
            return browser_login(grafana, FLOW + "/authorize?" + urlencode(query))
        grafana.sync(actor)
        return RedirectResponse(grafana.oauth.authorize(actor, query), 303)

    @router.post("/api/v1/grafana/configure", status_code=204)
    def configure(request: Request):
        actor = request.state.principal
        actor.require("observability.zone.manage")
        grafana.sync(actor, dashboards=True)

    @router.post(TOKEN)
    async def exchange(request: Request):
        form = dict(await form_data(request))
        client, secret = form.get("client_id", ""), form.get("client_secret", "")
        auth = request.headers.get("authorization", "")
        if auth.startswith("Basic "):
            try:
                client, secret = base64.b64decode(auth[6:], validate=True).decode().split(":", 1)
            except (ValueError, UnicodeError, binascii.Error) as exc:
                raise DomainError("unauthenticated", "Invalid Grafana OAuth client") from exc
        return await run_in_threadpool(grafana.oauth.exchange, client, secret, form)

    @router.get(USERINFO)
    def userinfo(request: Request):
        return grafana.userinfo(request.state.principal, request.state.grafana_user)

    @router.get(DATASOURCES + "/{scope}/{signal}/{suffix:path}")
    @router.post(DATASOURCES + "/{scope}/{signal}/{suffix:path}")
    async def datasource(scope: str, signal: str, suffix: str, request: Request):
        params = list(request.query_params.multi_items())
        if request.method == "POST":
            params.extend(await form_data(request))
        actor = request.state.principal
        zone = await run_in_threadpool(grafana.zone)
        if scope == INFRASTRUCTURE:
            actor.require("observability.zone.read" if signal == "prometheus" else "observability.zone.manage")
            tenant = INFRASTRUCTURE_SCOPE
        else:
            assigned = await run_in_threadpool(grafana.zones.assignment, actor, scope)
            if assigned.zoneId != zone.id:
                raise DomainError("not_found", "Grafana project source is not configured for this zone")
            tenant = scope
        route = "grafana/" + signal + "/" + suffix
        accept = request.headers.get("accept", "")
        result = await run_in_threadpool(queries.query_zone, zone.id, tenant, route, params, accept=accept)
        if isinstance(result, bytes):
            return Response(result, media_type=query_media_type("/read/" + route, accept))
        return result

    return router
