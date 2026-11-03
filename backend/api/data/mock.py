"""Synthetic implementations of the HTTP contracts."""
from __future__ import annotations
from fastapi import Request, WebSocket
from . import routers
from . import requests
from platform_backend.api.common.mock import bind_mock_router, fixture_response, mock_stream

async def get_data_connections(request: Request):
    return fixture_response('DataConnection', many=True, identity=None)

async def get_data_connections_id(request: Request, id: str):
    return fixture_response('DataConnection', many=False, identity=request.path_params.get('id'))

async def get_resources(request: Request):
    return fixture_response('DataResource', many=True, identity=None)

async def get_resources_id(request: Request, id: str):
    return fixture_response('DataResource', many=False, identity=request.path_params.get('id'))

async def get_resource_bindings(request: Request):
    return fixture_response('ResourceBinding', many=True, identity=None)

async def get_access_grants(request: Request):
    return fixture_response('AccessGrant', many=True, identity=None)

async def get_resources_id_schemas(request: Request, id: str):
    return fixture_response('DatabaseSchema', many=False, identity=request.path_params.get('id'))

async def get_schemas_id_tables(request: Request, id: str):
    return fixture_response('DatabaseTable', many=False, identity=request.path_params.get('id'))

async def get_tables_id(request: Request, id: str):
    return fixture_response('DatabaseTable', many=False, identity=request.path_params.get('id'))

async def post_tables_id_rows_read(request: Request, id: str, body: requests.PostTablesIdRowsReadInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_resources_id_queries(request: Request, id: str, body: requests.PostResourcesIdQueriesInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_query_results_id_exports(request: Request, id: str, body: requests.PostQueryResultsIdExportsInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def get_query_results_id_cells(request: Request, id: str):
    return fixture_response('QueryResult', many=False, identity=request.path_params.get('id'))

async def get_resources_id_objects(request: Request, id: str):
    return fixture_response('S3Entry', many=False, identity=request.path_params.get('id'))

async def get_resources_id_object(request: Request, id: str):
    return fixture_response('DataResource', many=False, identity=request.path_params.get('id'))

async def post_resources_id_downloads(request: Request, id: str, body: requests.PostResourcesIdDownloadsInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_resources_id_uploads(request: Request, id: str, body: requests.PostResourcesIdUploadsInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_transfers_id_parts(request: Request, id: str, body: requests.PostTransfersIdPartsInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_transfers_id_complete(request: Request, id: str, body: requests.PostTransfersIdCompleteInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_transfers_id_abort(request: Request, id: str, body: requests.PostTransfersIdAbortInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def get_transfers_id(request: Request, id: str):
    return fixture_response('Transfer', many=False, identity=request.path_params.get('id'))

async def post_data_connections(request: Request, body: requests.PostDataConnectionsInput):
    return fixture_response('Operation', many=False, identity=None)

async def patch_data_connections_id(request: Request, id: str, body: requests.PatchDataConnectionsIdInput):
    return fixture_response('DataConnection', many=False, identity=request.path_params.get('id'))

async def post_data_connections_id_check(request: Request, id: str, body: requests.PostDataConnectionsIdCheckInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_resources(request: Request, body: requests.PostResourcesInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_resources_id_adopt(request: Request, id: str, body: requests.PostResourcesIdAdoptInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def patch_resources_id(request: Request, id: str, body: requests.PatchResourcesIdInput):
    return fixture_response('DataResource', many=False, identity=request.path_params.get('id'))

async def post_resource_bindings(request: Request, body: requests.PostResourceBindingsInput):
    return fixture_response('Operation', many=False, identity=None)

async def delete_resource_bindings_id(request: Request, id: str, body: requests.DeleteResourceBindingsIdInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_access_grants(request: Request, body: requests.PostAccessGrantsInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_access_grants_id_rotate(request: Request, id: str, body: requests.PostAccessGrantsIdRotateInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_access_grants_id_revoke(request: Request, id: str, body: requests.PostAccessGrantsIdRevokeInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_resources_id_backups(request: Request, id: str, body: requests.PostResourcesIdBackupsInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_resources_id_deletion_plans(request: Request, id: str, body: requests.PostResourcesIdDeletionPlansInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def delete_resources_id(request: Request, id: str, body: requests.DeleteResourcesIdInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_resources_id_objects_delete_plan(request: Request, id: str, body: requests.PostResourcesIdObjectsDeletePlanInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_resources_id_objects_delete(request: Request, id: str, body: requests.PostResourcesIdObjectsDeleteInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def patch_resource_bindings_id(request: Request, id: str, body: requests.PatchResourceBindingsIdInput):
    return fixture_response('ResourceBinding', many=False, identity=request.path_params.get('id'))

async def get_backups(request: Request):
    return fixture_response('Backup', many=True, identity=None)

async def get_backups_id(request: Request, id: str):
    return fixture_response('Backup', many=False, identity=request.path_params.get('id'))

async def post_backups_id_restore_plans(request: Request, id: str, body: requests.PostBackupsIdRestorePlansInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_backups_id_restores(request: Request, id: str, body: requests.PostBackupsIdRestoresInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

def create_router():
    return bind_mock_router(routers.router, {
        routers.get_data_connections: get_data_connections,
        routers.get_data_connections_id: get_data_connections_id,
        routers.get_resources: get_resources,
        routers.get_resources_id: get_resources_id,
        routers.get_resource_bindings: get_resource_bindings,
        routers.get_access_grants: get_access_grants,
        routers.get_resources_id_schemas: get_resources_id_schemas,
        routers.get_schemas_id_tables: get_schemas_id_tables,
        routers.get_tables_id: get_tables_id,
        routers.post_tables_id_rows_read: post_tables_id_rows_read,
        routers.post_resources_id_queries: post_resources_id_queries,
        routers.post_query_results_id_exports: post_query_results_id_exports,
        routers.get_query_results_id_cells: get_query_results_id_cells,
        routers.get_resources_id_objects: get_resources_id_objects,
        routers.get_resources_id_object: get_resources_id_object,
        routers.post_resources_id_downloads: post_resources_id_downloads,
        routers.post_resources_id_uploads: post_resources_id_uploads,
        routers.post_transfers_id_parts: post_transfers_id_parts,
        routers.post_transfers_id_complete: post_transfers_id_complete,
        routers.post_transfers_id_abort: post_transfers_id_abort,
        routers.get_transfers_id: get_transfers_id,
        routers.post_data_connections: post_data_connections,
        routers.patch_data_connections_id: patch_data_connections_id,
        routers.post_data_connections_id_check: post_data_connections_id_check,
        routers.post_resources: post_resources,
        routers.post_resources_id_adopt: post_resources_id_adopt,
        routers.patch_resources_id: patch_resources_id,
        routers.post_resource_bindings: post_resource_bindings,
        routers.delete_resource_bindings_id: delete_resource_bindings_id,
        routers.post_access_grants: post_access_grants,
        routers.post_access_grants_id_rotate: post_access_grants_id_rotate,
        routers.post_access_grants_id_revoke: post_access_grants_id_revoke,
        routers.post_resources_id_backups: post_resources_id_backups,
        routers.post_resources_id_deletion_plans: post_resources_id_deletion_plans,
        routers.delete_resources_id: delete_resources_id,
        routers.post_resources_id_objects_delete_plan: post_resources_id_objects_delete_plan,
        routers.post_resources_id_objects_delete: post_resources_id_objects_delete,
        routers.patch_resource_bindings_id: patch_resource_bindings_id,
        routers.get_backups: get_backups,
        routers.get_backups_id: get_backups_id,
        routers.post_backups_id_restore_plans: post_backups_id_restore_plans,
        routers.post_backups_id_restores: post_backups_id_restores,
    })
