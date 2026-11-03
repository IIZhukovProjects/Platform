"""HTTP resource contracts; pending control handlers are intentionally empty."""
from __future__ import annotations
from fastapi import APIRouter, Request, WebSocket
from . import requests

router = APIRouter(prefix="/api/v1", tags=['applications'])

@router.get('/applications')
async def get_applications(request: Request):
    pass

@router.get('/applications/{applicationId}')
async def get_applications_id(request: Request, applicationId: str):
    pass

@router.post('/applications')
async def post_applications(request: Request, body: requests.PostApplicationsInput):
    pass

@router.patch('/applications/{id}')
async def patch_applications_id(request: Request, id: str, body: requests.PatchApplicationsIdInput):
    pass

@router.post('/applications/{id}/deletion-plans')
async def post_applications_id_deletion_plans(request: Request, id: str, body: requests.PostApplicationsIdDeletionPlansInput):
    pass

@router.delete('/applications/{id}')
async def delete_applications_id(request: Request, id: str, body: requests.DeleteApplicationsIdInput):
    pass

@router.post('/applications/{id}/environments')
async def post_applications_id_environments(request: Request, id: str, body: requests.PostApplicationsIdEnvironmentsInput):
    pass

@router.get('/environments')
async def get_environments(request: Request):
    pass

@router.get('/environments/{id}')
async def get_environments_id(request: Request, id: str):
    pass

@router.get('/environments/{id}/configuration-versions')
async def get_environments_id_configuration_versions(request: Request, id: str):
    pass

@router.post('/environments/{id}/configuration-versions')
async def post_environments_id_configuration_versions(request: Request, id: str, body: requests.PostEnvironmentsIdConfigurationVersionsInput):
    pass

@router.get('/applications/{applicationId}/environments')
async def get_application_environments(request: Request, applicationId: str):
    pass

@router.get('/applications/{applicationId}/services')
async def get_application_services(request: Request, applicationId: str):
    pass
