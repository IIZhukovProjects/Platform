"""Synthetic implementations of the HTTP contracts."""
from __future__ import annotations
from fastapi import Request, WebSocket
from . import routers
from . import requests
from platform_backend.api.common.mock import bind_mock_router, fixture_response, mock_stream

async def get_operations(request: Request):
    return fixture_response('Operation', many=True, identity=None)

async def get_operations_id(request: Request, id: str):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def get_operations_id_logs(request: Request, id: str):
    return fixture_response('LogEntry', many=False, identity=request.path_params.get('id'))

async def post_operations_id_cancel(request: Request, id: str, body: requests.PostOperationsIdCancelInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_operations_id_retry(request: Request, id: str, body: requests.PostOperationsIdRetryInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def get_events(request: Request):
    return mock_stream('Operation')

async def get_operations_id_events(request: Request, id: str):
    return mock_stream('Operation')

def create_router():
    return bind_mock_router(routers.router, {
        routers.get_operations: get_operations,
        routers.get_operations_id: get_operations_id,
        routers.get_operations_id_logs: get_operations_id_logs,
        routers.post_operations_id_cancel: post_operations_id_cancel,
        routers.post_operations_id_retry: post_operations_id_retry,
        routers.get_events: get_events,
        routers.get_operations_id_events: get_operations_id_events,
    })
