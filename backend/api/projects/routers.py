"""HTTP resource contracts; pending control handlers are intentionally empty."""
from __future__ import annotations
from fastapi import APIRouter, Request, WebSocket
from . import requests

router = APIRouter(prefix="/api/v1", tags=['projects'])

@router.get('/projects')
async def get_projects(request: Request):
    pass

@router.get('/projects/{id}')
async def get_projects_id(request: Request, id: str):
    pass

@router.post('/projects')
async def post_projects(request: Request, body: requests.PostProjectsInput):
    pass

@router.patch('/projects/{id}')
async def patch_projects_id(request: Request, id: str, body: requests.PatchProjectsIdInput):
    pass

@router.get('/services')
async def get_services(request: Request):
    pass

@router.get('/services/{id}')
async def get_services_id(request: Request, id: str):
    pass

@router.get('/projects/{projectId}/applications')
async def get_project_applications(request: Request, projectId: str):
    pass

@router.get('/projects/{projectId}/services')
async def get_project_services(request: Request, projectId: str):
    pass

@router.get('/projects/{projectId}/services/{serviceId}')
async def get_project_service(request: Request, projectId: str, serviceId: str):
    pass
