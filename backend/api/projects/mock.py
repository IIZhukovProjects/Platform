"""Synthetic implementations of the HTTP contracts."""
from __future__ import annotations
from fastapi import Request, WebSocket
from . import routers
from . import requests
from platform_backend.api.common.mock import bind_mock_router, fixture_response, mock_stream
from platform_backend.api.common.mock import project_catalog, entity_response
from platform_backend.api.common.errors import resource_or_404

async def get_projects(request: Request):
    return fixture_response('Project', many=True, identity=None)

async def get_projects_id(request: Request, id: str):
    return fixture_response('Project', many=False, identity=request.path_params.get('id'))

async def post_projects(request: Request, body: requests.PostProjectsInput):
    return fixture_response('Project', many=False, identity=None)

async def patch_projects_id(request: Request, id: str, body: requests.PatchProjectsIdInput):
    return fixture_response('Project', many=False, identity=request.path_params.get('id'))

async def get_services(request: Request):
    return fixture_response('Service', many=True, identity=None)

async def get_services_id(request: Request, id: str):
    return fixture_response('Service', many=False, identity=request.path_params.get('id'))


async def get_project_applications(request: Request, projectId: str):
    catalog = project_catalog()
    value = resource_or_404(catalog.project_applications, projectId)
    return entity_response('Application', value, many=True)

async def get_project_services(request: Request, projectId: str):
    catalog = project_catalog()
    value = resource_or_404(catalog.project_services, projectId)
    return entity_response('Service', value, many=True)

async def get_project_service(request: Request, projectId: str, serviceId: str):
    catalog = project_catalog()
    value = resource_or_404(catalog.project_service, projectId, serviceId)
    return entity_response('Service', [value], many=False)

def create_router():
    return bind_mock_router(routers.router, {
        routers.get_project_service: get_project_service,
        routers.get_project_services: get_project_services,
        routers.get_project_applications: get_project_applications,
        routers.get_projects: get_projects,
        routers.get_projects_id: get_projects_id,
        routers.post_projects: post_projects,
        routers.patch_projects_id: patch_projects_id,
        routers.get_services: get_services,
        routers.get_services_id: get_services_id,
    })
