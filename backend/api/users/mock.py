"""Synthetic implementations of the HTTP contracts."""
from __future__ import annotations
from fastapi import Request, WebSocket
from . import routers
from . import requests
from platform_backend.api.common.mock import bind_mock_router, fixture_response, mock_stream

async def get_roles(request: Request):
    return fixture_response('Role', many=True, identity=None)

async def get_users(request: Request):
    return fixture_response('User', many=True, identity=None)

async def get_users_id(request: Request, id: str):
    return fixture_response('User', many=False, identity=request.path_params.get('id'))

async def get_memberships(request: Request):
    return fixture_response('Membership', many=True, identity=None)

async def post_users(request: Request, body: requests.PostUsersInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_users_id_invitations(request: Request, id: str, body: requests.PostUsersIdInvitationsInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def patch_users_id(request: Request, id: str, body: requests.PatchUsersIdInput):
    return fixture_response('User', many=False, identity=request.path_params.get('id'))

async def post_memberships(request: Request, body: requests.PostMembershipsInput):
    return fixture_response('Operation', many=False, identity=None)

async def patch_memberships_id(request: Request, id: str, body: requests.PatchMembershipsIdInput):
    return fixture_response('Membership', many=False, identity=request.path_params.get('id'))

async def delete_memberships_id(request: Request, id: str, body: requests.DeleteMembershipsIdInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

def create_router():
    return bind_mock_router(routers.router, {
        routers.get_roles: get_roles,
        routers.get_users: get_users,
        routers.get_users_id: get_users_id,
        routers.get_memberships: get_memberships,
        routers.post_users: post_users,
        routers.post_users_id_invitations: post_users_id_invitations,
        routers.patch_users_id: patch_users_id,
        routers.post_memberships: post_memberships,
        routers.patch_memberships_id: patch_memberships_id,
        routers.delete_memberships_id: delete_memberships_id,
    })
