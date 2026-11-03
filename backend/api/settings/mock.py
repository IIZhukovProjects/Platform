"""Synthetic implementations of the HTTP contracts."""
from __future__ import annotations
from fastapi import Request, WebSocket
from . import routers
from . import requests
from platform_backend.modules.system import models
from platform_backend.api.common.mock import bind_mock_router, fixture_response, mock_stream

async def get_options_providers(request: Request):
    return {'items': [], 'page': {'hasMore': False, 'nextCursor': None}, 'meta': {'mock': True}}

async def get_options_repositories(request: Request):
    return {'items': [], 'page': {'hasMore': False, 'nextCursor': None}, 'meta': {'mock': True}}

async def get_options_placement(request: Request):
    return {'items': [], 'page': {'hasMore': False, 'nextCursor': None}, 'meta': {'mock': True}}

async def get_options_resources(request: Request):
    return {'items': [], 'page': {'hasMore': False, 'nextCursor': None}, 'meta': {'mock': True}}

async def get_options_secrets(request: Request):
    return {'items': [], 'page': {'hasMore': False, 'nextCursor': None}, 'meta': {'mock': True}}

async def get_settings(request: Request):
    return {'data': models.PlatformSettings().model_dump(mode='json'), 'meta': {'mock': True}}

async def patch_settings(request: Request, body: requests.PatchSettingsInput):
    return {'data': models.PlatformSettings().model_dump(mode='json'), 'meta': {'mock': True}}

async def get_integrations(request: Request):
    return fixture_response('Integration', many=True, identity=None)

async def get_integrations_id(request: Request, id: str):
    return fixture_response('Integration', many=False, identity=request.path_params.get('id'))

async def post_integrations(request: Request, body: requests.PostIntegrationsInput):
    return fixture_response('Operation', many=False, identity=None)

async def patch_integrations_id(request: Request, id: str, body: requests.PatchIntegrationsIdInput):
    return fixture_response('Integration', many=False, identity=request.path_params.get('id'))

async def post_integrations_id_check(request: Request, id: str, body: requests.PostIntegrationsIdCheckInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_integrations_id_disconnect(request: Request, id: str, body: requests.PostIntegrationsIdDisconnectInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

def create_router():
    return bind_mock_router(routers.router, {
        routers.get_options_providers: get_options_providers,
        routers.get_options_repositories: get_options_repositories,
        routers.get_options_placement: get_options_placement,
        routers.get_options_resources: get_options_resources,
        routers.get_options_secrets: get_options_secrets,
        routers.get_settings: get_settings,
        routers.patch_settings: patch_settings,
        routers.get_integrations: get_integrations,
        routers.get_integrations_id: get_integrations_id,
        routers.post_integrations: post_integrations,
        routers.patch_integrations_id: patch_integrations_id,
        routers.post_integrations_id_check: post_integrations_id_check,
        routers.post_integrations_id_disconnect: post_integrations_id_disconnect,
    })
