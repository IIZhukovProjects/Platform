"""HTTP resource contracts; pending control handlers are intentionally empty."""
from __future__ import annotations
from fastapi import APIRouter, Request, WebSocket
from . import requests

router = APIRouter(prefix="/api/v1", tags=['operations'])

@router.get('/operations')
async def get_operations(request: Request):
    pass

@router.get('/operations/{id}')
async def get_operations_id(request: Request, id: str):
    pass

@router.get('/operations/{id}/logs')
async def get_operations_id_logs(request: Request, id: str):
    pass

@router.post('/operations/{id}/cancel')
async def post_operations_id_cancel(request: Request, id: str, body: requests.PostOperationsIdCancelInput):
    pass

@router.post('/operations/{id}/retry')
async def post_operations_id_retry(request: Request, id: str, body: requests.PostOperationsIdRetryInput):
    pass

@router.get('/events')
async def get_events(request: Request):
    pass

@router.get('/operations/{id}/events')
async def get_operations_id_events(request: Request, id: str):
    pass
