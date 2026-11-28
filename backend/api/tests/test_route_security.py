"""Real lazy-router HTTP dispatch must keep authorization and audit templates."""
from fastapi import APIRouter,FastAPI,Request
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
import pytest
from starlette.routing import Match
from platform_backend.api.common.route_matching import match_route
from platform_backend.api.tests.support import api,store
from platform_backend.api.tests.test_identity import setup,PASSWORD


def test_nested_lazy_router_prefix_parameters_methods_and_custom_matching():
    seen=[]
    class ScopedRoute(APIRoute):
        def matches(self,scope):
            if (b'x-deny-route',b'yes') in scope.get('headers',[]):return Match.NONE,{}
            return super().matches(scope)
    app=FastAPI();parent=APIRouter();child=APIRouter(route_class=ScopedRoute)
    @child.get('/devices/{id:int}')
    def device(id:int):return {'id':id}
    parent.include_router(child,prefix='/users/{owner}')
    app.include_router(parent,prefix='/api/v1')
    @app.get('/api/v1/plain/{name}')
    def plain(name:str):return {'name':name}
    @app.middleware('http')
    async def capture(request:Request,next):
        seen.append(match_route(app.routes,request.scope));return await next(request)
    with TestClient(app) as client:
        assert client.get('/api/v1/users/alice/devices/17').json()=={'id':17}
        assert seen[-1]==('/api/v1/users/{owner}/devices/{id:int}',{'owner':'alice','id':17})
        assert client.post('/api/v1/users/alice/devices/17').status_code==405
        assert seen[-1] is None
        assert client.get('/api/v1/users/alice/devices/17',headers={'x-deny-route':'yes'}).status_code==404
        assert seen[-1] is None
        assert client.get('/api/v1/plain/name').status_code==200
        assert seen[-1]==('/api/v1/plain/{name}',{'name':'name'})


def test_unsupported_full_match_is_refused_instead_of_becoming_unmatched():
    class Unknown:
        def matches(self,scope):return Match.FULL,{}
    with pytest.raises(RuntimeError,match='authorization'):match_route([Unknown()],{'type':'http'})


def test_actual_platform_internet_configuration_control_token_and_anonymous(api):
    response=api.get('/api/v1/network/internet/configuration')
    assert response.status_code==200,response.text
    with TestClient(api.app) as anonymous:
        assert anonymous.get('/api/v1/network/internet/configuration').status_code==401


def test_actual_session_admin_and_nonadmin_are_authorized_before_included_handler(setup):
    app,admin,repo,settings=setup
    assert admin.get('/api/v1/network/internet/configuration').status_code==200
    import time
    from platform_backend.modules.identity.passwords import password_hash
    with repo.transaction() as records:
        records.add('users',id='viewer-route',email='viewer-route@example.org',login='viewer-route',
            name='Viewer',password_hash=password_hash(PASSWORD),status='active',is_admin=False,
            email_verified=True,created_at=time.time(),revision=1)
    with TestClient(app) as viewer:
        login=viewer.post('/api/v1/auth/login',json={'login':'viewer-route','password':PASSWORD})
        assert login.status_code==200
        assert viewer.get('/api/v1/network/internet/configuration').status_code==403
