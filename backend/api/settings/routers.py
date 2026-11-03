"""HTTP resource contracts; pending control handlers are intentionally empty."""
from __future__ import annotations
from fastapi import APIRouter, Request, WebSocket
from . import requests
from platform_backend.modules.system import models

router = APIRouter(prefix="/api/v1", tags=['settings'])

@router.get('/options/providers')
async def get_options_providers(request: Request):
    pass

@router.get('/options/repositories')
async def get_options_repositories(request: Request):
    pass

@router.get('/options/placement')
async def get_options_placement(request: Request):
    pass

@router.get('/options/resources')
async def get_options_resources(request: Request):
    pass

@router.get('/options/secrets')
async def get_options_secrets(request: Request):
    pass

@router.get('/settings')
async def get_settings(request: Request):
    pass

@router.patch('/settings')
async def patch_settings(request: Request, body: requests.PatchSettingsInput):
    pass

@router.get('/integrations')
async def get_integrations(request: Request):
    pass

@router.get('/integrations/{id}')
async def get_integrations_id(request: Request, id: str):
    pass

@router.post('/integrations')
async def post_integrations(request: Request, body: requests.PostIntegrationsInput):
    pass

@router.patch('/integrations/{id}')
async def patch_integrations_id(request: Request, id: str, body: requests.PatchIntegrationsIdInput):
    pass

@router.post('/integrations/{id}/check')
async def post_integrations_id_check(request: Request, id: str, body: requests.PostIntegrationsIdCheckInput):
    pass

@router.post('/integrations/{id}/disconnect')
async def post_integrations_id_disconnect(request: Request, id: str, body: requests.PostIntegrationsIdDisconnectInput):
    pass
