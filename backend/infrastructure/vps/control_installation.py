"""Private fixed-module control installer, delivered only over verified SSH."""
import base64
from dataclasses import dataclass,field
import hashlib
import json


@dataclass(frozen=True)
class ControlArtifact:
    node_id:str
    revision:int
    sha256:str
    content:bytes=field(repr=False)


def render(request):
    # Request originates only from the locked immutable control-delivery record.
    payload=base64.b64encode(json.dumps(request,separators=(',',':')).encode()).decode()
    expected={key:request[key] for key in ('nodeId','routeId','revision','incarnation','active','expiresAt')}
    source='payload='+repr(payload)+'\nexpected='+repr(expected)+'\n'+'''import base64,json,os,subprocess,tempfile
if os.geteuid()!=0:raise SystemExit('Root enrollment required')
os.umask(0o077)
fd,path=tempfile.mkstemp(prefix='.vpn-control-',dir='/var/lib/vpn-node')
try:
 with os.fdopen(fd,'wb') as stream:
  stream.write(base64.b64decode(payload,validate=True));stream.flush();os.fsync(stream.fileno())
 result=subprocess.run(['/opt/vpn-node/venv/bin/python','-I','-m','vpn_node.control_services','--request',path],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=150)
 if result.returncode:raise SystemExit('Control service installation failed')
 receipt=json.loads(result.stdout)
 allowed={'routeId','nodeId','revision','incarnation','active','expiresAt','status'}
 if set(receipt)!=allowed or any(receipt[key]!=expected[key] for key in expected) or receipt['status']!='configured':raise SystemExit('Invalid control installation receipt')
 print(json.dumps(receipt))
finally:
 os.unlink(path)
'''
    content=('#!/bin/sh\nset -eu\numask 077\n/opt/vpn-node/venv/bin/python -I - <<\'VPN_CONTROL_INSTALLER\'\n'+source+'VPN_CONTROL_INSTALLER\n').encode()
    return ControlArtifact(request['nodeId'],request['revision'],hashlib.sha256(content).hexdigest(),content)
