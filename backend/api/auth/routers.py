"""HTTP resource contracts; pending control handlers are intentionally empty."""
from __future__ import annotations
from fastapi import APIRouter, Request, WebSocket
from . import requests

router = APIRouter(prefix="/api/v1", tags=['auth'])

@router.get('/bootstrap')
async def get_bootstrap(request: Request):
    pass

@router.get('/session')
async def get_session(request: Request):
    pass

@router.delete('/session')
async def delete_session(request: Request, body: requests.DeleteSessionInput):
    pass

@router.post('/auth/passkeys/login/options')
async def post_auth_passkeys_login_options(request: Request, body: requests.PostAuthPasskeysLoginOptionsInput):
    pass

@router.post('/auth/passkeys/login/verify')
async def post_auth_passkeys_login_verify(request: Request, body: requests.PostAuthPasskeysLoginVerifyInput):
    pass

@router.post('/auth/passkeys/registration/options')
async def post_auth_passkeys_registration_options(request: Request, body: requests.PostAuthPasskeysRegistrationOptionsInput):
    pass

@router.post('/auth/passkeys/registration/verify')
async def post_auth_passkeys_registration_verify(request: Request, body: requests.PostAuthPasskeysRegistrationVerifyInput):
    pass

@router.get('/auth/passkeys')
async def get_auth_passkeys(request: Request):
    pass

@router.delete('/auth/passkeys/{id}')
async def delete_auth_passkeys_id(request: Request, id: str, body: requests.DeleteAuthPasskeysIdInput):
    pass

@router.post('/auth/step-up/options')
async def post_auth_step_up_options(request: Request, body: requests.PostAuthStepUpOptionsInput):
    pass

@router.post('/auth/step-up/verify')
async def post_auth_step_up_verify(request: Request, body: requests.PostAuthStepUpVerifyInput):
    pass

@router.post('/auth/enrollment/exchange')
async def post_auth_enrollment_exchange(request: Request, body: requests.PostAuthEnrollmentExchangeInput):
    pass

@router.post('/auth/recovery/start')
async def post_auth_recovery_start(request: Request, body: requests.PostAuthRecoveryStartInput):
    pass

@router.post('/auth/recovery/verify')
async def post_auth_recovery_verify(request: Request, body: requests.PostAuthRecoveryVerifyInput):
    pass

@router.post('/auth/github/connect')
async def post_auth_github_connect(request: Request, body: requests.PostAuthGithubConnectInput):
    pass

@router.get('/auth/github/callback')
async def get_auth_github_callback(request: Request):
    pass
