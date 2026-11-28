#!/usr/bin/env python3
"""Offline smoke test to run inside the built API image, without host mounts."""
import importlib.metadata as metadata
from pathlib import Path
from tempfile import TemporaryDirectory
from cryptography.fernet import Fernet
from sqlalchemy import select
from platform_backend.app import create_app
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
        paths={route.path for route in app.routes}
        for path in ('/api/v1/network/internet/application/configuration','/api/v1/network/internet/application/metrics',
                     '/api/v1/network/internet/controller/transports','/api/v1/network/internet/controller/relays',
                     '/api/v1/network/internet/controller/wg-forwards','/api/v1/vps/{id}/enrollment'):
            assert path in paths,path
        with store.engine.connect() as connection:
            assert max(connection.execute(select(versions.c.version)).scalars())==38
        print('API image factory: schema 38, VPN routes and agent/default version 0.2.5 verified offline')
    finally:store.engine.dispose()
