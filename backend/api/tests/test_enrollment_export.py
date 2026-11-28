import ast
import base64
from copy import deepcopy
import hashlib
import io
import json
import subprocess
import tarfile
from pathlib import Path

import pytest
from sqlalchemy import select,update

from platform_backend.api.tests.configuration_support import api,initial_configuration
from platform_backend.api.tests.agent_support import store,TOKEN
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.vps import enrollment as renderer
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps.enrollment import export_enrollment
from platform_backend.modules.vps import repository
from platform_backend.modules.vps.repository import hosts
from platform_backend.modules.vps.state_repository import audit_events

ADMIN=Principal("enrollment-admin",True)


def decode(artifact):
    text=artifact.content.decode()
    program=text.split("<<'PLATFORM_ENROLLMENT_PY'\n",1)[1].rsplit("\nPLATFORM_ENROLLMENT_PY",1)[0]
    module=ast.parse(program)
    constants=[node.value for node in ast.walk(module) if isinstance(node,ast.Constant) and isinstance(node.value,str)]
    for value in constants:
        try:
            payload=json.loads(base64.b64decode(value,validate=True))
            if isinstance(payload,dict) and "archiveSha256" in payload:return program,payload
        except (ValueError,UnicodeError):pass
    pytest.fail("No embedded enrollment payload")


def test_download_is_private_exact_audited_and_does_not_mark_host_applied(api,store,initial_configuration):
    before=repository.ensure_agent(store,"vps_one")
    response=api.get("/api/v1/vps/vps_one/enrollment")
    assert response.status_code==200,response.text
    assert response.headers["Cache-Control"]=="no-store"
    assert response.headers["Content-Type"]=="application/octet-stream"
    assert response.headers["X-Content-Type-Options"]=="nosniff"
    assert response.headers["X-Artifact-SHA256"]==hashlib.sha256(response.content).hexdigest()
    assert response.headers["X-Configuration-Generation"]==str(initial_configuration["generation"])
    artifact=export_enrollment(store,ADMIN,"vps_one")
    assert artifact.content==response.content
    assert TOKEN not in repr(artifact)
    program,payload=decode(artifact)
    assert payload["configuration"]==initial_configuration
    archive=base64.b64decode(payload["archive"])
    assert hashlib.sha256(archive).hexdigest()==payload["archiveSha256"]
    renderer.validate_archive(archive)
    assert "-I - <<" in artifact.content.decode()
    syntax=subprocess.run(["sh","-n"],input=artifact.content,capture_output=True)
    assert syntax.returncode==0,syntax.stderr
    after=repository.ensure_agent(store,"vps_one")
    assert before==after
    with store.engine.connect() as connection:
        rows=connection.execute(select(audit_events).where(audit_events.c.action=="agent.enrollment.export")).mappings().all()
    assert len(rows)==2
    assert all(TOKEN not in row["details"] for row in rows)
    anonymous=api.get("/api/v1/vps/vps_one/enrollment",headers={"Authorization":""})
    assert anonymous.status_code==401


def test_export_requires_both_permissions_current_credential_and_prepared_spec(store,initial_configuration):
    for actor in (Principal("reader",False),Principal("manager",False,(("platform",None,("vps.agent.manage",)),))):
        with pytest.raises(DomainError,match="Permission denied"):export_enrollment(store,actor,"vps_one")
    with store.engine.begin() as connection:
        connection.execute(update(hosts).where(hosts.c.id=="vps_one").values(credential=store.encrypt({"agent_token":"rotated-token-not-in-old-config"})))
    with pytest.raises(DomainError,match="current agent credential"):export_enrollment(store,ADMIN,"vps_one")


def test_export_revocation_during_render_is_rechecked_and_has_no_download_audit(store,initial_configuration,monkeypatch):
    original=renderer.render_enrollment
    def render(*args):
        result=original(*args)
        from platform_backend.modules.vps.state_repository import agents
        with store.engine.begin() as connection:
            connection.execute(update(agents).where(agents.c.host_id=="vps_one").values(desired_status="revoked"))
        return result
    monkeypatch.setattr("platform_backend.modules.vps.enrollment.render_enrollment",render)
    with pytest.raises(DomainError,match="changed during export"):export_enrollment(store,ADMIN,"vps_one")
    with store.engine.connect() as connection:
        assert not connection.execute(select(audit_events).where(audit_events.c.action=="agent.enrollment.export")).first()


@pytest.mark.parametrize("name,kind",[("../escape.py","file"),("agent/main.py","symlink"),("agent/no.py","file")])
def test_agent_archive_cannot_escape_or_omit_entrypoint(name,kind):
    raw=io.BytesIO()
    with tarfile.open(fileobj=raw,mode="w:gz") as archive:
        item=tarfile.TarInfo(name)
        if kind=="symlink":item.type=tarfile.SYMTYPE;item.linkname="/etc/shadow";archive.addfile(item)
        else:item.size=1;archive.addfile(item,io.BytesIO(b"x"))
    with pytest.raises(ValueError):renderer.validate_archive(raw.getvalue())



def test_unprepared_host_has_no_download_or_false_ready(store):
    before=store.host("vps_one")["status"]
    with pytest.raises(DomainError,match="Prepare desired"):
        export_enrollment(store,ADMIN,"vps_one")
    assert store.host("vps_one")["status"]==before
