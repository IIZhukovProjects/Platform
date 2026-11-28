#!/usr/bin/env python3
"""Offline smoke test to run inside the built API image, without host mounts."""
import importlib.metadata as metadata
from pathlib import Path
from tempfile import TemporaryDirectory
from cryptography.fernet import Fernet
from sqlalchemy import select
from platform_backend.app import create_app
from fastapi.testclient import TestClient
from platform_backend.api.common.route_matching import match_route
from platform_backend.modules.vps.repository import Store
from platform_backend.modules.vps.models import AGENT_VERSION
from platform_backend.api.vps.requests import AgentAction
from platform_backend.modules.vps.schema import versions
from agent.src.modules.identity import VERSION

assert metadata.version('platform-vps-agent')==VERSION==AGENT_VERSION=='0.2.5'
assert AgentAction().version=='0.2.5'
with TemporaryDirectory() as directory:
    root=Path(directory);store=Store('sqlite:///'+str(root/'platform.sqlite'),Fernet.generate_key(),root)
    try:
        app=create_app(store,'isolated-release-smoke-control')
        for path in ('/api/v1/network/internet/application/configuration','/api/v1/network/internet/application/metrics',
                     '/api/v1/network/internet/controller/transports','/api/v1/network/internet/controller/relays',
                     '/api/v1/network/internet/controller/wg-forwards','/api/v1/vps/{id}/enrollment'):
            scope=dict(type='http',method='GET',path=path.replace('{id}','isolated'),root_path='',headers=[])
            resolved=match_route(app.routes,scope)
            assert resolved is not None and resolved[0]==path,path
        with TestClient(app,client=('127.0.0.1',50000)) as client:
            url='/api/v1/network/internet/configuration'
            assert client.get(url).status_code==401
            assert client.get(url,headers={'Authorization':'Bearer isolated-release-smoke-control'}).status_code==200
        with store.engine.connect() as connection:
            assert max(connection.execute(select(versions.c.version)).scalars())==38
        print('API image factory: schema 38, VPN route resolution/authentication and agent/default version 0.2.5 verified offline')
    finally:store.engine.dispose()

from platform_backend.modules.network.egress_contracts import InternetConfiguration
from platform_backend.modules.network.wg_direct_policy import DirectProfile
schema=InternetConfiguration.model_json_schema()
assert 'wireguardDirectProfiles' in schema['properties']
assert 'directProfileId' in schema['$defs']['WireGuardIngress']['properties']
assert DirectProfile(id='ru',domains=['tbank.ru']).matches('cdn.tbank.ru')
try:DirectProfile(id='unsafe',networks=['8.0.0.0/6'])
except ValueError:pass
else:raise AssertionError('Direct profile accepted a CIDR containing private space')
print('WG direct-profile schema and suffix/public-CIDR validation verified offline')

from platform_backend.modules.network.egress_contracts import NodeApplyReceipt,NodeObservation
from platform_backend.modules.network.dns_receipt import FEATURE
from platform_backend.modules.network.dns_readiness import confirm
assert 'gatewayDNS' in NodeApplyReceipt.model_fields and 'gatewayDNSOperationId' in NodeObservation.model_fields
assert FEATURE=='internet-wg-dns-v1' and callable(confirm)
print('Typed gateway DNS receipt, capability and durable-operation readiness modules verified offline')
