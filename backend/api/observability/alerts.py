"""Project alert rules and the Telegram channel configuration."""

from typing import Annotated

from fastapi import APIRouter, Query, Request
from platform_backend.common.models import Model
from platform_backend.modules.observability.alert_models import (
    AlertDefinition,
    AlertRule,
    ProjectMonitor,
)
from pydantic import Field, SecretStr

PROJECT = "/projects/{project_id}/observability/alerts"
TELEGRAM = "/observability/alert-channels/telegram"
CHAT = "/me/alert-telegram"
Revision = Annotated[int, Query(ge=1)]


class Subscription(Model):
    enabled: bool


class TelegramConfig(Model):
    token: Annotated[SecretStr, Field(min_length=22, max_length=141)]
    proxyUrl: Annotated[SecretStr, Field(max_length=1024)] | None = None


class TelegramState(Model):
    enabled: bool
    revision: int = Field(ge=0)


def create_router(service):
    router = APIRouter(prefix="/api/v1", tags=["metric alerts"])

    @router.get('/observability/projects', response_model=list[ProjectMonitor])
    def overview(request: Request):
        return service.overview(request.state.principal)

    @router.get(PROJECT, response_model=list[AlertRule])
    def list_rules(project_id: str, request: Request):
        return service.listing(request.state.principal, project_id)

    @router.post(PROJECT, response_model=AlertRule, status_code=201)
    def create_rule(project_id: str, body: AlertDefinition, request: Request):
        return service.save(request.state.principal, project_id, body)

    @router.put(PROJECT + "/rules/{rule_id}", response_model=AlertRule)
    def update_rule(
        project_id: str,
        rule_id: str,
        revision: Revision,
        body: AlertDefinition,
        request: Request,
    ):
        return service.save(
            request.state.principal,
            project_id,
            body,
            identity=rule_id,
            revision=revision,
        )

    @router.delete(PROJECT + "/rules/{rule_id}", status_code=204)
    def delete_rule(
        project_id: str, rule_id: str, revision: Revision, request: Request
    ):
        service.delete(request.state.principal, project_id, rule_id, revision)

    @router.get(PROJECT + "/subscription")
    def get_subscription(project_id: str, request: Request):
        return service.subscription(request.state.principal, project_id)

    @router.put(PROJECT + "/subscription")
    def configure_subscription(project_id: str, body: Subscription, request: Request):
        return service.subscription(request.state.principal, project_id, body.enabled)

    @router.get(TELEGRAM)
    def get_channel(request: Request):
        return service.channel(request.state.principal)

    @router.put(TELEGRAM)
    def configure_channel(body: TelegramConfig, request: Request):
        return service.configure_channel(
            request.state.principal,
            body.token.get_secret_value(),
            body.proxyUrl.get_secret_value() if body.proxyUrl else None,
        )

    @router.put(TELEGRAM + '/state')
    def set_channel_state(body: TelegramState, request: Request):
        return service.set_channel_enabled(request.state.principal, body.enabled, body.revision)

    @router.delete(TELEGRAM, status_code=204)
    def disable_channel(request: Request):
        service.disable_channel(request.state.principal)

    @router.get(CHAT)
    def get_chat(request: Request):
        return service.chat(request.state.principal)

    @router.post(CHAT + "/link", status_code=201)
    def link_chat(request: Request):
        return service.link(request.state.principal)

    @router.delete(CHAT, status_code=204)
    def unlink_chat(request: Request):
        service.unlink(request.state.principal)

    return router
