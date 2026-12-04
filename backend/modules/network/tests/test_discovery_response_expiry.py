"""A signed descriptor must still be live after signing and transaction exit."""
from contextlib import contextmanager
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.network import egress_service
from .test_egress_discovery import system,resolve


@pytest.mark.parametrize('delay_phase',['sign','scope-exit'])
def test_discovery_never_returns_a_descriptor_expired_during_final_work(system,monkeypatch,delay_phase):
    now=[system.service.clock()]
    system.service.clock=lambda:now[0]
    encoded=[]
    encode=egress_service.jwt.encode
    def slow_encode(*args,**kwargs):
        token=encode(*args,**kwargs)
        encoded.append(True)
        if delay_phase=='sign':now[0]+=120
        return token
    monkeypatch.setattr(egress_service.jwt,'encode',slow_encode)
    transaction=system.service.repository.discovery_transaction
    @contextmanager
    def slow_exit(**kwargs):
        with transaction(**kwargs) as records:
            yield records
        if delay_phase=='scope-exit' and encoded:now[0]+=120
    monkeypatch.setattr(system.service.repository,'discovery_transaction',slow_exit)
    with pytest.raises(DomainError,match='expired during discovery') as error:
        resolve(system)
    assert error.value.code=='unavailable'
    assert encoded==[True]


def test_expired_after_signing_is_an_http503_without_credential(system,monkeypatch):
    from fastapi import FastAPI,HTTPException
    from fastapi.exception_handlers import http_exception_handler
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from platform_backend.api.network.egress import create_router
    from platform_backend.api.common.security import install_security
    from platform_backend.api.common.errors import install_domain_errors
    from platform_backend.modules.network.repository import NetworkRepository
    from platform_backend.modules.identity.repository import IdentityRepository
    from platform_backend.modules.identity.service import IdentityService
    now=[system.service.clock()];system.service.clock=lambda:now[0]
    encode=egress_service.jwt.encode
    def slow_encode(*args,**kwargs):
        token=encode(*args,**kwargs);now[0]+=120;return token
    monkeypatch.setattr(egress_service.jwt,'encode',slow_encode)
    app=FastAPI();app.add_exception_handler(HTTPException,http_exception_handler)
    app.state.observability_workloads=system.workloads
    app.state.network_access=SimpleNamespace(repository=NetworkRepository(system.store.engine))
    app.router.routes.extend(create_router(system.service).routes)
    install_domain_errors(app)
    identity=IdentityService(IdentityRepository(system.store.engine),system.store.config)
    install_security(app,identity,system.store,system.store.config,'test-control-token-not-a-secret')
    with TestClient(app) as client:
        response=client.post('/api/v1/network/internet/routes/resolve',
            headers={'Authorization':system.authorization},json={'bindingId':'vpn-ai'})
    assert response.status_code==503
    assert 'credential' not in response.json()
    assert 'Route proof expired during discovery' in response.text
