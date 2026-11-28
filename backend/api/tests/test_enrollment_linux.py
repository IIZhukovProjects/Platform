"""Opt-in Linux root enrollment wrapper; child installer is deliberately controlled.

This checks delivery/preflight/receipt secrecy, not real systemd host provisioning.
"""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
from uuid import uuid4
import pytest
import agent

from platform_backend.api.tests.configuration_support import initial_configuration
from platform_backend.api.tests.agent_support import store,TOKEN
from platform_backend.infrastructure.vps import enrollment as renderer


def remote_installer(bundle,archive_digest):
    # Deliberately untrusted receipt fields must not escape the wrapper's output.
    return "#!/bin/sh\npython3 - "+shlex.quote(bundle+"/configuration.json")+" <<'FIXTURE'\n"+r'''
import json,sys,hashlib
from pathlib import Path
config=json.loads(Path(sys.argv[1]).read_text())
root=Path('/var/lib/platform-agent');root.mkdir(parents=True,exist_ok=True)
marker=root/'child-effects';marker.write_text(str(int(marker.read_text())+1) if marker.exists() else '1')
digest=hashlib.sha256(json.dumps(config,sort_keys=True,separators=(',',':')).encode()).hexdigest()
print(json.dumps({'hostId':config['hostId'],'phase':'applied','appliedGeneration':config['generation'],
 'digest':digest,'agentToken':config['agent']['token']}))
'''+"\nFIXTURE\n"


@pytest.mark.skipif(os.environ.get("PLATFORM_TEST_ENROLLMENT_LINUX")!="1",reason="Explicit Docker root-wrapper opt-in")
def test_root_wrapper_preflight_and_bounded_receipt(store,initial_configuration,monkeypatch):
    monkeypatch.setattr(renderer,"remote_installer",remote_installer)
    archive=renderer.agent_archive(Path(agent.__file__).resolve().parent)
    artifact=renderer.render_enrollment(initial_configuration,archive)
    name="platform-enroll-qa-"+uuid4().hex[:12]
    label="iizhukov.vpn.test="+name
    def command(*args,input=None,check=True):
        result=subprocess.run(args,input=input,capture_output=True,timeout=90)
        if check:assert result.returncode==0,result.stdout.decode()+result.stderr.decode()
        return result
    def run(check=True):return command("docker","exec","-i",name,"sh","-s",input=artifact.content,check=check)
    def journal(values,lifecycle=None):
        program="""import json,sys,sqlite3,os
from pathlib import Path
os.umask(0o077)
p=json.load(sys.stdin)
root=Path('/var/lib/platform-agent');root.mkdir(parents=True,exist_ok=True)
folder=root/'configuration';folder.mkdir(exist_ok=True)
(folder/'status.json').write_text(json.dumps(p['status']))
path=root/'lifecycle.sqlite3'
if path.exists():path.unlink()
if p['identity'] is not None:
 db=sqlite3.connect(path);db.execute('CREATE TABLE identity(id INTEGER PRIMARY KEY,data TEXT)')
 db.execute('INSERT INTO identity VALUES(1,?)',(json.dumps(p['identity']),));db.commit();db.close()
"""
        command("docker","exec","-i",name,"python","-c",program,input=json.dumps({"status":values,"identity":lifecycle}).encode())
    try:
        command("docker","run","-d","--name",name,"--label",label,"--network","none","--cap-drop","ALL",
            "--security-opt","no-new-privileges",os.environ.get("PLATFORM_TEST_ENROLLMENT_IMAGE","python:3.12-slim"),"sleep","infinity")
        first=run()
        result=json.loads(first.stdout)
        assert set(result)=={"hostId","phase","appliedGeneration","digest"}
        assert TOKEN.encode() not in first.stdout+first.stderr
        good={"hostId":"vps_one","desiredGeneration":initial_configuration["generation"],"digest":result["digest"]}
        active={"activeHash":hashlib.sha256(TOKEN.encode()).hexdigest(),"revoked":False}
        for status,identity in (({**good,"hostId":"different"},None),
                ({**good,"desiredGeneration":good["desiredGeneration"]+1},None),
                ({**good,"digest":"wrong"},None),(good,{**active,"revoked":True}),
                (good,{**active,"activeHash":"rotated"})):
            journal(status,identity)
            failed=run(check=False)
            assert failed.returncode==1
            assert TOKEN.encode() not in failed.stdout+failed.stderr
            effects=command("docker","exec",name,"cat","/var/lib/platform-agent/child-effects")
            assert effects.stdout==b"1" # Refused before executing even the controlled child.
        journal(good,active)
        assert json.loads(run().stdout)==result
        assert command("docker","exec",name,"cat","/var/lib/platform-agent/child-effects").stdout==b"2"
    finally:command("docker","rm","-f",name,check=False)
