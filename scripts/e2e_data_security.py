import base64
import json
import sys
from pathlib import Path
from uuid import uuid4

from e2e_data import (
    TRUST,
    access,
    api,
    call,
    check,
    cluster,
    connect_ssh,
    credential,
    decommission,
    owner_sql,
    policy,
    provision,
    resource,
    save,
    state,
    upload_file,
    wait,
)

SDK = """import json,sys
import psycopg
from botocore.exceptions import ClientError
import redis
from platform_backend.modules.vps.repository import Store
from platform_backend.modules.data.repository import DataRepository
from platform_backend.modules.secrets.service import SecretService
from platform_backend.modules.secrets.repository import SecretRepository
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from platform_backend.modules.identity.service import Principal
from platform_backend.infrastructure.data.s3 import S3Browser
from platform_backend.infrastructure.data.valkey import ValkeyBrowser
v=json.load(sys.stdin);s=Store();repo=DataRepository(s.engine)
with repo.transaction() as rec:co=rec.one('connections',v['connection'])
se=SecretService(SecretRepository(s.engine),ProjectRepository(s.engine),EncryptedSecretStorage(s.config,s.cipher));secret=se.reveal(Principal('service:e2e',True),v['secret'])['value'];cred=json.loads(secret)
def denied(fn,exceptions):
 try:fn()
 except exceptions:return
 raise AssertionError('Expected storage access denial')
if v['kind']=='postgresql':
 def connect():return psycopg.connect(host=co.host,port=co.port,dbname=v['name'],user=cred['user'],password=cred['password'],sslmode='disable',autocommit=True)
 if v['revoked']:denied(connect,psycopg.OperationalError)
 else:
  with connect() as c:
   assert c.execute('SELECT label FROM public.items').fetchone()[0]=='hello'
   denied(lambda:c.execute("INSERT INTO public.items VALUES (2,'forbidden')"),psycopg.errors.InsufficientPrivilege)
elif v['kind']=='s3':
 client=S3Browser('10.77.0.0/16').client(co,secret)
 try:
  if v['revoked']:denied(lambda:client.get_object(Bucket=v['name'],Key='hello.txt'),ClientError)
  else:
   data=client.get_object(Bucket=v['name'],Key='hello.txt');assert data['Body'].read()==b'hello';data['Body'].close()
   denied(lambda:client.put_object(Bucket=v['name'],Key='forbidden',Body=b'forbidden'),ClientError)
 finally:client.close()
else:
 client=ValkeyBrowser('10.77.0.0/16').client(co,secret)
 try:
  if v['revoked']:denied(client.ping,redis.AuthenticationError)
  else:
   assert client.get(v['name']+':token')==b'hello'
   denied(lambda:client.set(v['name']+':token','forbidden'),redis.ResponseError)
   denied(lambda:client.get('other:token'),redis.ResponseError)
   denied(lambda:client.execute_command('CONFIG','GET','*'),redis.ResponseError)
 finally:client.close();client.connection_pool.disconnect()
print('storage ACL verified')
"""


def sdk(c, r, g, revoked):
    payload = {
        "kind": c["kind"],
        "connection": r["readConnectionId"],
        "name": r["name"],
        "secret": g["secretRef"],
        "revoked": revoked,
    }
    conn, _ = connect_ssh(credential("vps1"), TRUST)
    try:
        upload_file(conn, "/tmp/data-acl.py", SDK)
        _, out, err = conn.exec_command(
            "docker cp /tmp/data-acl.py platform-data-access-worker-1:/tmp/data-acl.py && docker exec -i platform-data-access-worker-1 python /tmp/data-acl.py"
        )
        out.channel.sendall(json.dumps(payload).encode())
        out.channel.shutdown_write()
        out.read()
        error = err.read().decode()
        code = out.channel.recv_exit_status()
        if code:
            # Native diagnostics are retained privately, never printed with credentials.
            p = Path("/tmp/platform-data-acl-error.log")
            p.touch(mode=0o600)
            p.write_text(error)
            raise RuntimeError("Storage ACL assertion failed; private diagnostic saved")
    finally:
        conn.close()


def run_security(kind):
    with api() as a:
        c = provision(a, cluster(a, kind, "-acl"))
        r = resource(a, c)
        state["securityCurrent"] = {"cluster": c, "resource": r}
        save()
        if kind == "postgresql":
            owner_sql(
                c,
                r,
                "CREATE TABLE public.items (id integer PRIMARY KEY, label text NOT NULL); INSERT INTO public.items VALUES (1,'hello');",
            )
        elif kind == "s3":
            access(
                a,
                r,
                "/objects/mutations",
                {
                    "key": "hello.txt",
                    "operation": "put",
                    "contentBase64": base64.b64encode(b"hello").decode(),
                    "force": True,
                },
            )
        else:
            access(
                a,
                r,
                "/keys/mutations",
                {"key": "token", "operation": "replace", "value": "hello"},
            )
        idem = uuid4().hex
        result = call(
            a,
            "POST",
            "/data-resources/" + r["id"] + "/grants",
            {"name": "E2E reader", "access": "read"},
            key=idem,
        )
        again = call(
            a,
            "POST",
            "/data-resources/" + r["id"] + "/grants",
            {"name": "E2E reader", "access": "read"},
            key=idem,
        )
        assert (
            again["grant"]["id"] == result["grant"]["id"]
            and again["job"]["id"] == result["job"]["id"]
        )
        wait(a, result["job"])
        g = next(
            g
            for g in call(a, "GET", "/data-grants")
            if g["id"] == result["grant"]["id"]
        )
        state["securityCurrent"]["grant"] = g
        save()
        sdk(c, r, g, False)
        check(kind + " custom read credentials reject writes + idempotency")
        # Import a real external connection to the same engine; storage stays managed by source.
        source = next(
            co
            for co in call(a, "GET", "/data-connections")
            if co["id"] == r["readConnectionId"]
        )
        ext = call(
            a,
            "POST",
            "/data-clusters",
            {
                "name": state["run"] + "-" + kind + "-external",
                "kind": kind,
                "engine": c["engine"],
                "management": "external",
                "bindings": [{"projectId": state["project"]["id"]}],
            },
        )
        state["clusters"].append(ext["id"])
        save()
        fields = (
            "name",
            "purpose",
            "host",
            "port",
            "database",
            "tlsMode",
            "credentialRef",
            "fallbackHosts",
            "sentinelHosts",
            "sentinelPort",
            "sentinelName",
            "region",
        )
        body = {k: source[k] for k in fields}
        body["clusterId"] = ext["id"]
        co = call(a, "POST", "/data-connections", body)
        er = call(
            a,
            "POST",
            "/data-clusters/" + ext["id"] + "/resources",
            {
                "kind": r["kind"],
                "name": r["name"],
                "readConnectionId": co["id"],
                "bindings": [{"projectId": state["project"]["id"]}],
            },
        )
        if kind == "postgresql":
            assert access(a, er, "/rows", {"table": "items"})["rows"][0][1] == "hello"
        elif kind == "s3":
            assert (
                base64.b64decode(
                    access(a, er, "/objects/preview", {"key": "hello.txt"})[
                        "contentBase64"
                    ]
                )
                == b"hello"
            )
        else:
            assert access(a, er, "/keys/read", {"key": "token"})["value"] == "hello"
        check(kind + " external connection catalog + real read")
        wait(a, call(a, "DELETE", "/data-grants/" + g["id"]))
        sdk(c, r, g, True)
        check(kind + " revoked credentials rejected by engine")
        current = call(a, "GET", "/data-resources/" + er["id"])
        call(a, "DELETE", "/data-resources/" + er["id"], revision=current["revision"])
        current = call(a, "GET", "/data-clusters/" + ext["id"])
        call(a, "DELETE", "/data-clusters/" + ext["id"], revision=current["revision"])
        policy(a, c, False)
        decommission(a, c)


if __name__ == "__main__":
    run_security(sys.argv[1])
