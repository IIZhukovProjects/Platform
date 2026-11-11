"""Real Redis protocol and local S3 HTTP integration; no VPS or production services."""
import base64
from datetime import datetime,timezone
import json
import shutil
import socket
import subprocess
import time
from threading import Event
from uuid import uuid4
import pytest
from platform_backend.modules.data.models import Connection,Resource
from platform_backend.infrastructure.data.valkey import ValkeyBrowser
from platform_backend.infrastructure.data.s3 import S3Browser
from platform_backend.infrastructure.data.administration import NativeAdministration
from platform_backend.common.errors import DomainError


def models(port,kind="kv"):
    now=datetime.now(timezone.utc)
    connection=Connection(id="connection",revision=1,createdAt=now,updatedAt=now,clusterId="cluster",name="Test",purpose="browsing-write",host="127.0.0.1",port=port,database="demo",tlsMode="disable",credentialRef="secret",region="us-east-1")
    resource=Resource(id="resource",revision=1,createdAt=now,updatedAt=now,clusterId="cluster",kind="kv-namespace" if kind=="kv" else "s3-bucket",name="demo")
    return connection,resource

@pytest.fixture
def redis_service(tmp_path):
    redis=pytest.importorskip("redis")
    binary=shutil.which("redis-server") or shutil.which("valkey-server")
    if not binary: pytest.skip("Install a local Redis/Valkey binary")
    with socket.socket() as sock: sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
    password=uuid4().hex
    acl=tmp_path/"users.acl";acl.write_text("user default on >"+password+" ~* &* +@all\n")
    config=tmp_path/"redis.conf";config.write_text(f"bind 127.0.0.1\nport {port}\ndir {tmp_path}\naclfile {acl}\nsave \"\"\nappendonly no\n")
    process=subprocess.Popen([binary,str(config)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    client=redis.Redis(host="127.0.0.1",port=port,password=password,socket_timeout=1)
    try:
        for _ in range(100):
            try:
                if client.ping(): break
            except redis.RedisError: time.sleep(.03)
        else: pytest.fail("Local Redis did not start")
        yield port,json.dumps({"user":"default","password":password}),client
    finally:
        client.close();process.terminate()
        try:process.wait(timeout=5)
        except subprocess.TimeoutExpired:process.kill();process.wait()


def test_valkey_types_cas_ttl_and_namespace(redis_service):
    port,secret,admin=redis_service
    connection,resource=models(port);browser=ValkeyBrowser("127.0.0.0/8")
    admin.set("other:hidden","not-visible")
    request={"key":"token","operation":"replace","type":"string","value":"first","expectedToken":None,"ttlSeconds":60,"keepTTL":True}
    browser.execute(connection,resource,secret,"keys.mutate",request,Event())
    read=browser.execute(connection,resource,secret,"keys.read",{"key":"token","limit":100},Event())
    assert read["value"]=="first" and 0<read["ttlMs"]<=60000
    request.update(value="second",expectedToken=read["token"],ttlSeconds=None)
    browser.execute(connection,resource,secret,"keys.mutate",request,Event())
    with pytest.raises(DomainError,match="changed"): browser.execute(connection,resource,secret,"keys.mutate",request,Event())
    page=browser.execute(connection,resource,secret,"keys.scan",{"cursor":0,"pattern":"*","limit":100},Event())
    assert page["rows"]==[["token"]]
    for kind,val in (("hash",{"field":"value"}),("list",["a","b"]),("set",["a","b"]),("zset",{"a":1,"b":2})):
        browser.execute(connection,resource,secret,"keys.mutate",{**request,"key":kind,"type":kind,"value":val,"expectedToken":None},Event())
        assert browser.execute(connection,resource,secret,"keys.read",{"key":kind,"limit":100},Event())["type"]==kind


def test_kv_real_acl_and_revoke(redis_service):
    import redis
    port,secret,admin=redis_service
    connection,resource=models(port)
    connection=connection.model_copy(update={"purpose":"administration"})
    driver=NativeAdministration("127.0.0.0/8")
    login="app";password=uuid4().hex
    driver.kv_grant(connection,secret,resource,login,password,"write")
    client=redis.Redis(host="127.0.0.1",port=port,username=login,password=password)
    try:
        client.set("demo:key","allowed")
        with pytest.raises(redis.ResponseError): client.get("other:hidden")
        with pytest.raises(redis.ResponseError): client.execute_command("CONFIG","GET","*")
        with pytest.raises(redis.ResponseError): client.scan()
        from types import SimpleNamespace
        driver.revoke(connection,secret,resource,SimpleNamespace(login=login))
        with pytest.raises(redis.RedisError): client.ping()
    finally:client.close()

@pytest.fixture
def s3_service():
    server_module=pytest.importorskip("moto.server")
    server=server_module.ThreadedMotoServer(ip_address="127.0.0.1",port=0,verbose=False);server.start()
    host,port=server.get_host_and_port()
    try: yield port
    finally:server.stop()


def test_s3_http_browser_previews_and_transfers(s3_service):
    connection,resource=models(s3_service,"s3");browser=S3Browser("127.0.0.0/8")
    secret=json.dumps({"accessKeyId":"test-access","secretAccessKey":"test-secret"})
    client=browser.client(connection,secret)
    try:client.create_bucket(Bucket="demo")
    finally:client.close()
    content=base64.b64encode(b"hello object").decode()
    put=browser.execute(connection,resource,secret,"objects.mutate",{"key":"folder/file.txt","operation":"put","contentBase64":content,"contentType":"text/plain","force":True},Event())
    page=browser.execute(connection,resource,secret,"objects.list",{"prefix":"folder/","cursor":None,"limit":100},Event())
    assert page["rows"][0][0]=="folder/file.txt"
    preview=browser.execute(connection,resource,secret,"objects.preview",{"key":"folder/file.txt","limitBytes":100},Event())
    assert base64.b64decode(preview["contentBase64"])==b"hello object"
    transfer=browser.execute(connection,resource,secret,"objects.transfer",{"key":"folder/file.txt","method":"download","maxBytes":100},Event())
    assert transfer["method"]=="GET" and transfer["expiresIn"]==600
    assert "test-secret" not in transfer["url"]
    with pytest.raises(DomainError): browser.execute(connection,resource,secret,"objects.mutate",{"key":"folder/file.txt","operation":"delete","force":False},Event())
    browser.execute(connection,resource,secret,"objects.mutate",{"key":"folder/file.txt","operation":"delete","force":True},Event())
