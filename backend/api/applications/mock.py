"""Synthetic implementations of the HTTP contracts."""
from __future__ import annotations
from fastapi import Request, WebSocket
from . import routers
from . import requests
from platform_backend.api.common.mock import bind_mock_router, fixture_response, mock_stream
from platform_backend.api.common.mock import project_catalog, entity_response
from platform_backend.api.common.errors import resource_or_404

async def get_applications(request: Request):
    return fixture_response('Application', many=True, identity=None)

async def get_applications_id(request: Request, applicationId: str):
    return entity_response('Application', [resource_or_404(project_catalog().application, applicationId)])

async def post_applications(request: Request, body: requests.PostApplicationsInput):
    return fixture_response('Application', many=False, identity=None)

async def patch_applications_id(request: Request, id: str, body: requests.PatchApplicationsIdInput):
    return entity_response('Application', [resource_or_404(project_catalog().application, id)])

async def post_applications_id_deletion_plans(request: Request, id: str, body: requests.PostApplicationsIdDeletionPlansInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def delete_applications_id(request: Request, id: str, body: requests.DeleteApplicationsIdInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_applications_id_environments(request: Request, id: str, body: requests.PostApplicationsIdEnvironmentsInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def get_environments(request: Request):
    return fixture_response('Environment', many=True, identity=None)

async def get_environments_id(request: Request, id: str):
    return fixture_response('Environment', many=False, identity=request.path_params.get('id'))

async def get_environments_id_configuration_versions(request: Request, id: str):
    return fixture_response('ConfigurationVersion', many=False, identity=request.path_params.get('id'))

async def post_environments_id_configuration_versions(request: Request, id: str, body: requests.PostEnvironmentsIdConfigurationVersionsInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))


async def get_application_environments(request: Request, applicationId: str):
    catalog = project_catalog()
    value = resource_or_404(catalog.application_environments, applicationId)
    return entity_response('Environment', value, many=True)

async def get_application_services(request: Request, applicationId: str):
    catalog = project_catalog()
    value = resource_or_404(catalog.application_services, applicationId)
    return entity_response('Service', value, many=True)

def create_router():
    return bind_mock_router(routers.router, {
        routers.get_application_services: get_application_services,
        routers.get_application_environments: get_application_environments,
        routers.get_applications: get_applications,
        routers.get_applications_id: get_applications_id,
        routers.post_applications: post_applications,
        routers.patch_applications_id: patch_applications_id,
        routers.post_applications_id_deletion_plans: post_applications_id_deletion_plans,
        routers.delete_applications_id: delete_applications_id,
        routers.post_applications_id_environments: post_applications_id_environments,
        routers.get_environments: get_environments,
        routers.get_environments_id: get_environments_id,
        routers.get_environments_id_configuration_versions: get_environments_id_configuration_versions,
        routers.post_environments_id_configuration_versions: post_environments_id_configuration_versions,
    })
