"""HTTP resource contracts; pending control handlers are intentionally empty."""
from __future__ import annotations
from fastapi import APIRouter, Request, WebSocket
from . import requests

router = APIRouter(prefix="/api/v1", tags=['users'])

@router.get('/roles')
async def get_roles(request: Request):
    pass

@router.get('/users')
async def get_users(request: Request):
    pass

@router.get('/users/{id}')
async def get_users_id(request: Request, id: str):
    pass

@router.get('/memberships')
async def get_memberships(request: Request):
    pass

@router.post('/users')
async def post_users(request: Request, body: requests.PostUsersInput):
    pass

@router.post('/users/{id}/invitations')
async def post_users_id_invitations(request: Request, id: str, body: requests.PostUsersIdInvitationsInput):
    pass

@router.patch('/users/{id}')
async def patch_users_id(request: Request, id: str, body: requests.PatchUsersIdInput):
    pass

@router.post('/memberships')
async def post_memberships(request: Request, body: requests.PostMembershipsInput):
    pass

@router.patch('/memberships/{id}')
async def patch_memberships_id(request: Request, id: str, body: requests.PatchMembershipsIdInput):
    pass

@router.delete('/memberships/{id}')
async def delete_memberships_id(request: Request, id: str, body: requests.DeleteMembershipsIdInput):
    pass
