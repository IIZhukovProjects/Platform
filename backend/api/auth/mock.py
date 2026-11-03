"""Synthetic implementations of the HTTP contracts."""
from __future__ import annotations
from fastapi import Request, WebSocket
from . import routers
from . import requests
from platform_backend.api.common.mock import bind_mock_router, fixture_response, mock_stream

async def get_bootstrap(request: Request):
    return fixture_response('Session', many=False, identity=None)

async def get_session(request: Request):
    return fixture_response('Session', many=False, identity=None)

async def delete_session(request: Request, body: requests.DeleteSessionInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_auth_passkeys_login_options(request: Request, body: requests.PostAuthPasskeysLoginOptionsInput):
    return {'challenge': 'mock-challenge', 'rpId': 'localhost', 'allowCredentials': [], 'meta': {'mock': True}}

async def post_auth_passkeys_login_verify(request: Request, body: requests.PostAuthPasskeysLoginVerifyInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_auth_passkeys_registration_options(request: Request, body: requests.PostAuthPasskeysRegistrationOptionsInput):
    return {'challenge': 'mock-challenge', 'rpId': 'localhost', 'allowCredentials': [], 'meta': {'mock': True}}

async def post_auth_passkeys_registration_verify(request: Request, body: requests.PostAuthPasskeysRegistrationVerifyInput):
    return fixture_response('Operation', many=False, identity=None)

async def get_auth_passkeys(request: Request):
    return fixture_response('Passkey', many=False, identity=None)

async def delete_auth_passkeys_id(request: Request, id: str, body: requests.DeleteAuthPasskeysIdInput):
    return fixture_response('Operation', many=False, identity=request.path_params.get('id'))

async def post_auth_step_up_options(request: Request, body: requests.PostAuthStepUpOptionsInput):
    return {'challenge': 'mock-challenge', 'rpId': 'localhost', 'allowCredentials': [], 'meta': {'mock': True}}

async def post_auth_step_up_verify(request: Request, body: requests.PostAuthStepUpVerifyInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_auth_enrollment_exchange(request: Request, body: requests.PostAuthEnrollmentExchangeInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_auth_recovery_start(request: Request, body: requests.PostAuthRecoveryStartInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_auth_recovery_verify(request: Request, body: requests.PostAuthRecoveryVerifyInput):
    return fixture_response('Operation', many=False, identity=None)

async def post_auth_github_connect(request: Request, body: requests.PostAuthGithubConnectInput):
    return fixture_response('Operation', many=False, identity=None)

async def get_auth_github_callback(request: Request):
    return fixture_response('Operation', many=False, identity=None)

def create_router():
    return bind_mock_router(routers.router, {
        routers.get_bootstrap: get_bootstrap,
        routers.get_session: get_session,
        routers.delete_session: delete_session,
        routers.post_auth_passkeys_login_options: post_auth_passkeys_login_options,
        routers.post_auth_passkeys_login_verify: post_auth_passkeys_login_verify,
        routers.post_auth_passkeys_registration_options: post_auth_passkeys_registration_options,
        routers.post_auth_passkeys_registration_verify: post_auth_passkeys_registration_verify,
        routers.get_auth_passkeys: get_auth_passkeys,
        routers.delete_auth_passkeys_id: delete_auth_passkeys_id,
        routers.post_auth_step_up_options: post_auth_step_up_options,
        routers.post_auth_step_up_verify: post_auth_step_up_verify,
        routers.post_auth_enrollment_exchange: post_auth_enrollment_exchange,
        routers.post_auth_recovery_start: post_auth_recovery_start,
        routers.post_auth_recovery_verify: post_auth_recovery_verify,
        routers.post_auth_github_connect: post_auth_github_connect,
        routers.get_auth_github_callback: get_auth_github_callback,
    })
