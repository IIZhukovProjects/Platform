#!/usr/bin/env python3
"""Check installed release wheels outside the source tree, without remote I/O."""
import argparse
import hashlib
import importlib
import importlib.metadata as metadata
from pathlib import Path
import sys
import tomllib
import zipfile

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--installed',type=Path,required=True)
parser.add_argument('--wheels',type=Path,required=True)
args=parser.parse_args();root=args.installed.resolve();sys.path.insert(0,str(root))
source=Path(__file__).resolve().parents[1]
expected=tomllib.loads((source/'agent/pyproject.toml').read_text())['project']['version']
modules=['agent.src.modules.dns_receipt','platform_backend.modules.network.dns_receipt',
 'platform_backend.modules.network.dns_readiness','platform_vps_worker.internet_nodes','agent.src.modules.internet','agent.src.modules.transport_metrics','agent.src.modules.wg_metrics',
 'platform_backend.api.common.route_matching','platform_backend.api.common.security',
 'platform_backend.api.network.egress','platform_backend.modules.network.metric_history',
 'platform_backend.modules.network.wg_direct_policy','platform_backend.modules.network.egress_contracts',
 'platform_backend.modules.network.wg_forward_delivery','platform_backend.infrastructure.vps.enrollment',
 'platform_backend.modules.vps.control_delivery','platform_vps_worker.transport','platform_vps_worker.relay',
 'platform_vps_worker.wg_forward','platform_cli.enrollment']
contents={}
for wheel in args.wheels.glob('*.whl'):
    with zipfile.ZipFile(wheel) as archive:
        for name in archive.namelist():
            if name.endswith('.py'):
                if name in contents:raise SystemExit('Overlapping wheel module: '+name)
                contents[name]=hashlib.sha256(archive.read(name)).digest()
for name in modules:
    module=importlib.import_module(name);path=Path(module.__file__).resolve()
    if not path.is_relative_to(root):raise SystemExit('Import escaped installed release: '+name)
    key=path.relative_to(root).as_posix()
    if contents.get(key)!=hashlib.sha256(path.read_bytes()).digest():
        raise SystemExit('Installed module differs from wheel: '+name)
from agent.src.modules.identity import VERSION
from platform_backend.modules.vps.models import AGENT_VERSION
if not VERSION==AGENT_VERSION==metadata.version('platform-vps-agent')==expected:
    raise SystemExit('Agent package/runtime/backend version mismatch')
if 'platform-vps-agent=='+expected not in metadata.requires('platform-backend-api'):
    raise SystemExit('Backend wheel pins another agent')
print('Verified installed wheel contents, '+str(len(modules))+' VPN/control/enrollment/history modules and agent version '+expected)
