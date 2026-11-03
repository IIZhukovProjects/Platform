"""Synthetic implementations of the HTTP contracts."""
from __future__ import annotations
from fastapi import Request, WebSocket
from . import routers
from platform_backend.api.common.mock import bind_mock_router, fixture_response, mock_stream

async def get_overview(request: Request):
    return fixture_response('Overview', many=False, identity=None)

def create_router():
    return bind_mock_router(routers.router, {
        routers.get_overview: get_overview,
    })
