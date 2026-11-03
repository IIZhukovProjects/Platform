"""HTTP resource contracts; pending control handlers are intentionally empty."""
from __future__ import annotations
from fastapi import APIRouter, Request, WebSocket
from . import requests

router = APIRouter(prefix="/api/v1", tags=['deployments'])

@router.get('/configuration-versions/{id}')
async def get_configuration_versions_id(request: Request, id: str):
    pass

@router.get('/deployment-plans/{id}')
async def get_deployment_plans_id(request: Request, id: str):
    pass

@router.get('/deployments')
async def get_deployments(request: Request):
    pass

@router.get('/deployments/{id}')
async def get_deployments_id(request: Request, id: str):
    pass

@router.post('/deployment-plans')
async def post_deployment_plans(request: Request, body: requests.PostDeploymentPlansInput):
    pass

@router.post('/deployments')
async def post_deployments(request: Request, body: requests.PostDeploymentsInput):
    pass

@router.post('/deployments/{id}/rollback-plans')
async def post_deployments_id_rollback_plans(request: Request, id: str, body: requests.PostDeploymentsIdRollbackPlansInput):
    pass

@router.get('/builds')
async def get_builds(request: Request):
    pass

@router.get('/builds/{id}')
async def get_builds_id(request: Request, id: str):
    pass

@router.get('/artifacts/{id}')
async def get_artifacts_id(request: Request, id: str):
    pass

@router.post('/artifacts/{id}/download')
async def post_artifacts_id_download(request: Request, id: str, body: requests.PostArtifactsIdDownloadInput):
    pass

@router.post('/builds')
async def post_builds(request: Request, body: requests.PostBuildsInput):
    pass

@router.post('/builds/{id}/retry')
async def post_builds_id_retry(request: Request, id: str, body: requests.PostBuildsIdRetryInput):
    pass

@router.post('/builds/{id}/releases')
async def post_builds_id_releases(request: Request, id: str, body: requests.PostBuildsIdReleasesInput):
    pass

@router.get('/releases')
async def get_releases(request: Request):
    pass

@router.get('/releases/{id}')
async def get_releases_id(request: Request, id: str):
    pass

@router.get('/repositories/{id}/refs')
async def get_repositories_id_refs(request: Request, id: str):
    pass

@router.get('/repositories/{id}/manifest')
async def get_repositories_id_manifest(request: Request, id: str):
    pass

@router.get('/repositories')
async def get_repositories(request: Request):
    pass

@router.get('/source-snapshots/{id}')
async def get_source_snapshots_id(request: Request, id: str):
    pass

@router.post('/repositories')
async def post_repositories(request: Request, body: requests.PostRepositoriesInput):
    pass

@router.post('/repositories/{id}/sync')
async def post_repositories_id_sync(request: Request, id: str, body: requests.PostRepositoriesIdSyncInput):
    pass

@router.get('/instances')
async def get_instances(request: Request):
    pass

@router.get('/instances/{id}')
async def get_instances_id(request: Request, id: str):
    pass

@router.post('/instances/{id}/restart')
async def post_instances_id_restart(request: Request, id: str, body: requests.PostInstancesIdRestartInput):
    pass
