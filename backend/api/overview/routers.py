"""HTTP resource contracts; pending control handlers are intentionally empty."""
from __future__ import annotations
from fastapi import APIRouter, Request, WebSocket

router = APIRouter(prefix="/api/v1", tags=['overview'])

@router.get('/overview')
async def get_overview(request: Request):
    pass
