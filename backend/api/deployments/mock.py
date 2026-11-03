"""Synthetic implementations of the HTTP contracts."""
from __future__ import annotations
from fastapi import Request, WebSocket
from . import routers
from . import requests
from platform_backend.api.common.mock import bind_mock_router, fixture_response, mock_stream

async def get_configuration_versions_id(request: Request, id: str):
    return fixture_response('ConfigurationVersion', many=False, identity=request.path_params.get('id'))

async def get_deployment_plans_id(request: Request, id: str):
    return fixture_response('DeploymentPlan', many=False, identity=request.path_params.get('id'))

async def get_deployments(request: Request):
    return fixture_response('Deployment', many=True, identity=None)

async def get_deployments_id(request: Request, id: str):
    return fixture_response('Deployment', many=False, identity=request.path_params.get('id'))

async def post_deployment_plans(request: Request, body: requests.PostDeploymentPlansInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_deployments(request: Request, body: requests.PostDeploymentsInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_deployments_id_rollback_plans(request: Request, id: str, body: requests.PostDeploymentsIdRollbackPlansInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def get_builds(request: Request):
    return fixture_response('Build', many=True, identity=None)

async def get_builds_id(request: Request, id: str):
    return fixture_response('Build', many=False, identity=request.path_params.get('id'))

async def get_artifacts_id(request: Request, id: str):
    return fixture_response('Artifact', many=False, identity=request.path_params.get('id'))

async def post_artifacts_id_download(request: Request, id: str, body: requests.PostArtifactsIdDownloadInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_builds(request: Request, body: requests.PostBuildsInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_builds_id_retry(request: Request, id: str, body: requests.PostBuildsIdRetryInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_builds_id_releases(request: Request, id: str, body: requests.PostBuildsIdReleasesInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def get_releases(request: Request):
    return fixture_response('Release', many=True, identity=None)

async def get_releases_id(request: Request, id: str):
    return fixture_response('Release', many=False, identity=request.path_params.get('id'))

async def get_repositories_id_refs(request: Request, id: str):
    return fixture_response('Repository', many=False, identity=request.path_params.get('id'))

async def get_repositories_id_manifest(request: Request, id: str):
    return fixture_response('Repository', many=False, identity=request.path_params.get('id'))

async def get_repositories(request: Request):
    return fixture_response('Repository', many=True, identity=None)

async def get_source_snapshots_id(request: Request, id: str):
    return fixture_response('SourceSnapshot', many=False, identity=request.path_params.get('id'))

async def post_repositories(request: Request, body: requests.PostRepositoriesInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_repositories_id_sync(request: Request, id: str, body: requests.PostRepositoriesIdSyncInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def get_instances(request: Request):
    return fixture_response('Instance', many=True, identity=None)

async def get_instances_id(request: Request, id: str):
    return fixture_response('Instance', many=False, identity=request.path_params.get('id'))

async def post_instances_id_restart(request: Request, id: str, body: requests.PostInstancesIdRestartInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

def create_router():
    return bind_mock_router(routers.router, {
        routers.get_configuration_versions_id: get_configuration_versions_id,
        routers.get_deployment_plans_id: get_deployment_plans_id,
        routers.get_deployments: get_deployments,
        routers.get_deployments_id: get_deployments_id,
        routers.post_deployment_plans: post_deployment_plans,
        routers.post_deployments: post_deployments,
        routers.post_deployments_id_rollback_plans: post_deployments_id_rollback_plans,
        routers.get_builds: get_builds,
        routers.get_builds_id: get_builds_id,
        routers.get_artifacts_id: get_artifacts_id,
        routers.post_artifacts_id_download: post_artifacts_id_download,
        routers.post_builds: post_builds,
        routers.post_builds_id_retry: post_builds_id_retry,
        routers.post_builds_id_releases: post_builds_id_releases,
        routers.get_releases: get_releases,
        routers.get_releases_id: get_releases_id,
        routers.get_repositories_id_refs: get_repositories_id_refs,
        routers.get_repositories_id_manifest: get_repositories_id_manifest,
        routers.get_repositories: get_repositories,
        routers.get_source_snapshots_id: get_source_snapshots_id,
        routers.post_repositories: post_repositories,
        routers.post_repositories_id_sync: post_repositories_id_sync,
        routers.get_instances: get_instances,
        routers.get_instances_id: get_instances_id,
        routers.post_instances_id_restart: post_instances_id_restart,
    })
