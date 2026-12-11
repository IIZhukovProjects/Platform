import hashlib
import json
import os
import httpx
import pytest
from platform_cli.client import Client,ClientError,private_write
from platform_cli.main import execute,parser

SCRIPT=b"#!/bin/sh\n# fixture private material: never-print-root-secret\n"
STATE={"apiUrl":"http://10.78.0.1:8000","deviceId":"device","session":"session","csrf":"csrf"}


def response(body=SCRIPT,digest=None):
    return httpx.Response(200,content=body,headers={"Content-Type":"application/octet-stream",
        "X-Artifact-SHA256":digest or hashlib.sha256(body).hexdigest(),"X-Configuration-Generation":"7"})


def test_cli_enrollment_is_private_verified_and_never_prints_script(tmp_path,capsys):
    calls=[]
    def handler(request):
        calls.append(request)
        assert request.headers["Cookie"]=="platform_session=session"
        assert request.headers["X-Platform-Device-Id"]=="device"
        assert "Authorization" not in request.headers
        return response()
    client=Client(STATE.copy(),transport=httpx.MockTransport(handler))
    output=tmp_path/"enrollment"/"foreign.sh"
    config=tmp_path/"config"
    private_write(config/"credentials.json",json.dumps(STATE))
    try:
        assert execute(parser().parse_args(["--config-dir",str(config),"vps","enrollment","vps_one","--output",str(output)]),client)==0
        printed=capsys.readouterr()
        assert "never-print-root-secret" not in printed.out+printed.err
        assert json.loads(printed.out)["generation"]==7
        assert output.read_bytes()==SCRIPT
        assert output.stat().st_mode&0o777==0o600
        assert output.parent.stat().st_mode&0o777==0o700
        assert calls[0].url.path=="/api/v1/vps/vps_one/enrollment"
        with pytest.raises(ClientError,match="overwrite"):client.download_enrollment("/vps/vps_one/enrollment",output)
    finally:client.close()


def test_bad_checksum_or_metadata_does_not_publish_or_echo_file(tmp_path):
    output=tmp_path/"private"/"script.sh"
    client=Client(STATE.copy(),transport=httpx.MockTransport(lambda request:response(digest="0"*64)))
    try:
        with pytest.raises(ClientError,match="checksum"):client.download_enrollment("/vps/id/enrollment",output)
        assert not output.exists() and list(output.parent.iterdir())==[]
    finally:client.close()
    client=Client(STATE.copy(),transport=httpx.MockTransport(lambda request:httpx.Response(200,json={"secret":"never-print-root-secret"})))
    try:
        with pytest.raises(ClientError,match="metadata") as exc:client.download_enrollment("/vps/id/enrollment",output)
        assert "never-print-root-secret" not in str(exc.value)
        assert not output.exists()
    finally:client.close()


def test_public_or_symlinked_output_parent_is_rejected_before_network(tmp_path):
    def handler(request):pytest.fail("Unsafe output must be refused before download")
    client=Client(STATE.copy(),transport=httpx.MockTransport(handler))
    folder=tmp_path/"public";folder.mkdir(mode=0o755);folder.chmod(0o755)  # Independent of the operator process umask.
    private=tmp_path/"private";private.mkdir(mode=0o700)
    link=tmp_path/"link";link.symlink_to(private,target_is_directory=True)
    try:
        for parent in (folder,link):
            with pytest.raises(ClientError,match="private directory"):client.download_enrollment("/vps/id/enrollment",parent/"secret.sh")
    finally:client.close()



def test_control_installer_cli_checks_revision_and_preserves_private_download_guards(tmp_path,capsys):
    revision=3;calls=[]
    def handler(request):
        calls.append(request)
        assert request.headers['Cookie']=='platform_session=session'
        return httpx.Response(200,content=SCRIPT,headers={'Content-Type':'application/octet-stream','X-Artifact-SHA256':hashlib.sha256(SCRIPT).hexdigest(),'X-Control-Delivery-Revision':str(revision)})
    client=Client(STATE.copy(),transport=httpx.MockTransport(handler));config=tmp_path/'config';private_write(config/'credentials.json',json.dumps(STATE))
    output=tmp_path/'private'/'control.sh'
    try:
        args=parser().parse_args(['--config-dir',str(config),'vps','control-installer','de','actrl_test','ru1','--revision','3','--output',str(output)])
        assert execute(args,client)==0
        printed=capsys.readouterr();assert 'never-print-root-secret' not in printed.out+printed.err
        assert json.loads(printed.out)['revision']==3 and output.stat().st_mode&0o777==0o600
        assert calls[0].url.path=='/api/v1/vps/de/agent/control-routes/actrl_test/installers/ru1'
        assert calls[0].url.params['revision']=='3'
        output.unlink();revision=2
        with pytest.raises(ClientError,match='revision mismatch'):
            client.download_control_installer('/vps/de/control',output,3)
        assert not output.exists() and list(output.parent.iterdir())==[]
    finally:client.close()



@pytest.mark.parametrize("action", ["prepare", "confirm"])
def test_enrollment_queue_commands_keep_explicit_idempotency_and_session(tmp_path, capsys, action):
    calls = []
    def handler(request):
        calls.append(request)
        assert request.method == "POST"
        assert request.url.path == "/api/v1/vps/vps_one/enrollment/" + action
        assert request.headers["Idempotency-Key"] == "operator-step-1"
        assert request.headers["Cookie"] == "platform_session=session"
        assert request.headers["X-CSRF-Token"] == "csrf"
        return httpx.Response(202, json={"data": {"id": "operation_prepared"}})
    client = Client(STATE.copy(), transport=httpx.MockTransport(handler))
    try:
        config = tmp_path / "config"
        private_write(config / "credentials.json", json.dumps(STATE))
        args = parser().parse_args(["--config-dir", str(config), "vps", "enrollment-" + action, "vps_one", "--idempotency-key", "operator-step-1"])
        assert execute(args, client) == 0
        assert len(calls) == 1
    finally:
        client.close()


def test_prepare_cli_sends_explicit_initial_settings_and_generation(tmp_path,capsys):
    body={'expectedGeneration':1,'settings':{'packages':{'docker':False,'compose':False,'wireguard':True,'dns':True,'nginx':False},'ingress':{'enabled':False},'terminalEnabled':True}}
    settings=tmp_path/'initial.json';settings.write_text(json.dumps(body));calls=[]
    def handler(request):
        calls.append(request)
        assert json.loads(request.content)==body and request.headers['Idempotency-Key']=='settings-1'
        return httpx.Response(202,json={'data':{'id':'prepared'}})
    client=Client(STATE.copy(),transport=httpx.MockTransport(handler))
    try:
        config=tmp_path/'config';private_write(config/'credentials.json',json.dumps(STATE))
        args=parser().parse_args(['--config-dir',str(config),'vps','enrollment-prepare','vps_one','--settings',str(settings),'--idempotency-key','settings-1'])
        assert execute(args,client)==0 and len(calls)==1
    finally:client.close()


def test_prepare_cli_refuses_non_settings_json_before_network(tmp_path):
    from platform_cli.enrollment import preparation_input
    path=tmp_path/'not-settings.json';path.write_text(json.dumps({'session':'never-send-credential'}))
    with pytest.raises(ClientError,match='generation'):preparation_input(path)



def test_initial_host_key_cli_binds_console_key_to_endpoint_revision(tmp_path, capsys):
    calls = []
    def handler(request):
        calls.append(request)
        assert request.url.path == "/api/v1/vps/vps_one/enrollment/host-key"
        assert request.headers["If-Match"] == '"3"'
        assert request.headers["X-CSRF-Token"] == "csrf"
        body = json.loads(request.content)
        assert body == {"sshHost":"192.0.2.3","sshPort":22,"keyType":"ssh-ed25519",
            "keyData":"fixture-public-key-data","fingerprint":"SHA256:independently-verified"}
        return httpx.Response(200,json={"vpsId":"vps_one","verificationSource":"operator-supplied"})
    client = Client(STATE.copy(), transport=httpx.MockTransport(handler))
    config = tmp_path/"config";private_write(config/"credentials.json",json.dumps(STATE))
    public = tmp_path/"host.pub";public.write_text("ssh-ed25519 fixture-public-key-data provider-console\n")
    command = ["--config-dir",str(config),"vps","initial-host-key","vps_one","--host","192.0.2.3",
        "--public-key",str(public),"--fingerprint","SHA256:independently-verified","--revision","3"]
    try:
        assert execute(parser().parse_args(command), client)==0
        assert len(calls)==1 and "fixture-public-key-data" not in capsys.readouterr().out
        public.write_text("-----BEGIN PRIVATE KEY-----\nsecret\n-----END PRIVATE KEY-----")
        with pytest.raises(ClientError,match="public key"):
            execute(parser().parse_args(command),client)
        assert len(calls)==1
    finally:client.close()
