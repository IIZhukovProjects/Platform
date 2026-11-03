"""Synthetic implementations of the HTTP contracts."""
from __future__ import annotations
from fastapi import Request, WebSocket
from . import routers
from . import requests
from platform_backend.api.common.mock import bind_mock_router, fixture_response, mock_stream

async def get_metrics(request: Request):
    return fixture_response('MetricSeries', many=True, identity=None)

async def get_logs(request: Request):
    return fixture_response('LogEntry', many=True, identity=None)

async def post_observability_explore_links(request: Request, body: requests.PostObservabilityExploreLinksInput):
    return fixture_response('Operation', many=False, identity=None)

async def get_logs_stream(request: Request):
    return mock_stream('LogEntry')

async def get_alerts(request: Request):
    return fixture_response('Alert', many=True, identity=None)

async def get_alerts_id(request: Request, id: str):
    return fixture_response('Alert', many=False, identity=request.path_params.get('id'))

async def post_alerts_id_acknowledgements(request: Request, id: str, body: requests.PostAlertsIdAcknowledgementsInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def get_notifications(request: Request):
    return fixture_response('Notification', many=True, identity=None)

async def post_notifications_id_read(request: Request, id: str, body: requests.PostNotificationsIdReadInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_notifications_read(request: Request, body: requests.PostNotificationsReadInput):
    return fixture_response('Operation', many=False, identity=None)

async def get_audit_events(request: Request):
    return fixture_response('AuditEvent', many=True, identity=None)

def create_router():
    return bind_mock_router(routers.router, {
        routers.get_metrics: get_metrics,
        routers.get_logs: get_logs,
        routers.post_observability_explore_links: post_observability_explore_links,
        routers.get_logs_stream: get_logs_stream,
        routers.get_alerts: get_alerts,
        routers.get_alerts_id: get_alerts_id,
        routers.post_alerts_id_acknowledgements: post_alerts_id_acknowledgements,
        routers.get_notifications: get_notifications,
        routers.post_notifications_id_read: post_notifications_id_read,
        routers.post_notifications_read: post_notifications_read,
        routers.get_audit_events: get_audit_events,
    })
