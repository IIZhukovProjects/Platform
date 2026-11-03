"""Synthetic implementations of the HTTP contracts."""
from __future__ import annotations
from fastapi import Request, WebSocket
from . import routers
from . import requests
from platform_backend.api.common.mock import bind_mock_router, fixture_response, mock_stream

async def get_secrets(request: Request):
    return fixture_response('Secret', many=True, identity=None)

async def get_secrets_id(request: Request, id: str):
    return fixture_response('Secret', many=False, identity=request.path_params.get('id'))

async def get_secret_bindings(request: Request):
    return fixture_response('SecretBinding', many=True, identity=None)

async def post_secrets(request: Request, body: requests.PostSecretsInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_secrets_id_rotate(request: Request, id: str, body: requests.PostSecretsIdRotateInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_secret_bindings(request: Request, body: requests.PostSecretBindingsInput):
    return fixture_response('Operation', many=False, identity=None)

async def delete_secret_bindings_id(request: Request, id: str, body: requests.DeleteSecretBindingsIdInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_secrets_id_reveal(request: Request, id: str, body: requests.PostSecretsIdRevealInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def get_credentials(request: Request):
    return fixture_response('CredentialMetadata', many=True, identity=None)

async def post_credentials(request: Request, body: requests.PostCredentialsInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_credentials_id_rotate(request: Request, id: str, body: requests.PostCredentialsIdRotateInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def delete_credentials_id(request: Request, id: str, body: requests.DeleteCredentialsIdInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def patch_secret_bindings_id(request: Request, id: str, body: requests.PatchSecretBindingsIdInput):
    return fixture_response('SecretBinding', many=False, identity=request.path_params.get('id'))

async def patch_secrets_id(request: Request, id: str, body: requests.PatchSecretsIdInput):
    return fixture_response('Secret', many=False, identity=request.path_params.get('id'))

async def post_secrets_id_deletion_plans(request: Request, id: str, body: requests.PostSecretsIdDeletionPlansInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def delete_secrets_id(request: Request, id: str, body: requests.DeleteSecretsIdInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

def create_router():
    return bind_mock_router(routers.router, {
        routers.get_secrets: get_secrets,
        routers.get_secrets_id: get_secrets_id,
        routers.get_secret_bindings: get_secret_bindings,
        routers.post_secrets: post_secrets,
        routers.post_secrets_id_rotate: post_secrets_id_rotate,
        routers.post_secret_bindings: post_secret_bindings,
        routers.delete_secret_bindings_id: delete_secret_bindings_id,
        routers.post_secrets_id_reveal: post_secrets_id_reveal,
        routers.get_credentials: get_credentials,
        routers.post_credentials: post_credentials,
        routers.post_credentials_id_rotate: post_credentials_id_rotate,
        routers.delete_credentials_id: delete_credentials_id,
        routers.patch_secret_bindings_id: patch_secret_bindings_id,
        routers.patch_secrets_id: patch_secrets_id,
        routers.post_secrets_id_deletion_plans: post_secrets_id_deletion_plans,
        routers.delete_secrets_id: delete_secrets_id,
    })
