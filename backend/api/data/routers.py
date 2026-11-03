"""HTTP resource contracts; pending control handlers are intentionally empty."""
from __future__ import annotations
from fastapi import APIRouter, Request, WebSocket
from . import requests

router = APIRouter(prefix="/api/v1", tags=['data'])

@router.get('/data-connections')
async def get_data_connections(request: Request):
    pass

@router.get('/data-connections/{id}')
async def get_data_connections_id(request: Request, id: str):
    pass

@router.get('/resources')
async def get_resources(request: Request):
    pass

@router.get('/resources/{id}')
async def get_resources_id(request: Request, id: str):
    pass

@router.get('/resource-bindings')
async def get_resource_bindings(request: Request):
    pass

@router.get('/access-grants')
async def get_access_grants(request: Request):
    pass

@router.get('/resources/{id}/schemas')
async def get_resources_id_schemas(request: Request, id: str):
    pass

@router.get('/schemas/{id}/tables')
async def get_schemas_id_tables(request: Request, id: str):
    pass

@router.get('/tables/{id}')
async def get_tables_id(request: Request, id: str):
    pass

@router.post('/tables/{id}/rows:read')
async def post_tables_id_rows_read(request: Request, id: str, body: requests.PostTablesIdRowsReadInput):
    pass

@router.post('/resources/{id}/queries')
async def post_resources_id_queries(request: Request, id: str, body: requests.PostResourcesIdQueriesInput):
    pass

@router.post('/query-results/{id}/exports')
async def post_query_results_id_exports(request: Request, id: str, body: requests.PostQueryResultsIdExportsInput):
    pass

@router.get('/query-results/{id}/cells')
async def get_query_results_id_cells(request: Request, id: str):
    pass

@router.get('/resources/{id}/objects')
async def get_resources_id_objects(request: Request, id: str):
    pass

@router.get('/resources/{id}/object')
async def get_resources_id_object(request: Request, id: str):
    pass

@router.post('/resources/{id}/downloads')
async def post_resources_id_downloads(request: Request, id: str, body: requests.PostResourcesIdDownloadsInput):
    pass

@router.post('/resources/{id}/uploads')
async def post_resources_id_uploads(request: Request, id: str, body: requests.PostResourcesIdUploadsInput):
    pass

@router.post('/transfers/{id}/parts')
async def post_transfers_id_parts(request: Request, id: str, body: requests.PostTransfersIdPartsInput):
    pass

@router.post('/transfers/{id}/complete')
async def post_transfers_id_complete(request: Request, id: str, body: requests.PostTransfersIdCompleteInput):
    pass

@router.post('/transfers/{id}/abort')
async def post_transfers_id_abort(request: Request, id: str, body: requests.PostTransfersIdAbortInput):
    pass

@router.get('/transfers/{id}')
async def get_transfers_id(request: Request, id: str):
    pass

@router.post('/data-connections')
async def post_data_connections(request: Request, body: requests.PostDataConnectionsInput):
    pass

@router.patch('/data-connections/{id}')
async def patch_data_connections_id(request: Request, id: str, body: requests.PatchDataConnectionsIdInput):
    pass

@router.post('/data-connections/{id}/check')
async def post_data_connections_id_check(request: Request, id: str, body: requests.PostDataConnectionsIdCheckInput):
    pass

@router.post('/resources')
async def post_resources(request: Request, body: requests.PostResourcesInput):
    pass

@router.post('/resources/{id}/adopt')
async def post_resources_id_adopt(request: Request, id: str, body: requests.PostResourcesIdAdoptInput):
    pass

@router.patch('/resources/{id}')
async def patch_resources_id(request: Request, id: str, body: requests.PatchResourcesIdInput):
    pass

@router.post('/resource-bindings')
async def post_resource_bindings(request: Request, body: requests.PostResourceBindingsInput):
    pass

@router.delete('/resource-bindings/{id}')
async def delete_resource_bindings_id(request: Request, id: str, body: requests.DeleteResourceBindingsIdInput):
    pass

@router.post('/access-grants')
async def post_access_grants(request: Request, body: requests.PostAccessGrantsInput):
    pass

@router.post('/access-grants/{id}/rotate')
async def post_access_grants_id_rotate(request: Request, id: str, body: requests.PostAccessGrantsIdRotateInput):
    pass

@router.post('/access-grants/{id}/revoke')
async def post_access_grants_id_revoke(request: Request, id: str, body: requests.PostAccessGrantsIdRevokeInput):
    pass

@router.post('/resources/{id}/backups')
async def post_resources_id_backups(request: Request, id: str, body: requests.PostResourcesIdBackupsInput):
    pass

@router.post('/resources/{id}/deletion-plans')
async def post_resources_id_deletion_plans(request: Request, id: str, body: requests.PostResourcesIdDeletionPlansInput):
    pass

@router.delete('/resources/{id}')
async def delete_resources_id(request: Request, id: str, body: requests.DeleteResourcesIdInput):
    pass

@router.post('/resources/{id}/objects:delete-plan')
async def post_resources_id_objects_delete_plan(request: Request, id: str, body: requests.PostResourcesIdObjectsDeletePlanInput):
    pass

@router.post('/resources/{id}/objects:delete')
async def post_resources_id_objects_delete(request: Request, id: str, body: requests.PostResourcesIdObjectsDeleteInput):
    pass

@router.patch('/resource-bindings/{id}')
async def patch_resource_bindings_id(request: Request, id: str, body: requests.PatchResourceBindingsIdInput):
    pass

@router.get('/backups')
async def get_backups(request: Request):
    pass

@router.get('/backups/{id}')
async def get_backups_id(request: Request, id: str):
    pass

@router.post('/backups/{id}/restore-plans')
async def post_backups_id_restore_plans(request: Request, id: str, body: requests.PostBackupsIdRestorePlansInput):
    pass

@router.post('/backups/{id}/restores')
async def post_backups_id_restores(request: Request, id: str, body: requests.PostBackupsIdRestoresInput):
    pass
