"""HTTP resource contracts; pending control handlers are intentionally empty."""
from __future__ import annotations
from fastapi import APIRouter, Request, WebSocket
from . import requests

router = APIRouter(prefix="/api/v1", tags=['observability'])

@router.get('/metrics')
async def get_metrics(request: Request):
    pass

@router.get('/logs')
async def get_logs(request: Request):
    pass

@router.post('/observability/explore-links')
async def post_observability_explore_links(request: Request, body: requests.PostObservabilityExploreLinksInput):
    pass

@router.get('/logs/stream')
async def get_logs_stream(request: Request):
    pass

@router.get('/alerts')
async def get_alerts(request: Request):
    pass

@router.get('/alerts/{id}')
async def get_alerts_id(request: Request, id: str):
    pass

@router.post('/alerts/{id}/acknowledgements')
async def post_alerts_id_acknowledgements(request: Request, id: str, body: requests.PostAlertsIdAcknowledgementsInput):
    pass

@router.get('/notifications')
async def get_notifications(request: Request):
    pass

@router.post('/notifications/{id}/read')
async def post_notifications_id_read(request: Request, id: str, body: requests.PostNotificationsIdReadInput):
    pass

@router.post('/notifications/read')
async def post_notifications_read(request: Request, body: requests.PostNotificationsReadInput):
    pass

@router.get('/audit-events')
async def get_audit_events(request: Request):
    pass
