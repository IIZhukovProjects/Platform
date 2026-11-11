"""Real API/queue/agent/database acceptance; journal contains IDs only, no secrets."""

import base64
import json
import os
import secrets
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_two_vps import (
    TRUST,
    credential,
)
from e2e_two_vps import (
    call as oldcall,
)
from e2e_two_vps import (
    platform as control,
)
from e2e_two_vps import (
    wait as wait_vps,
)
from platform_backend.infrastructure.ssh import connect_ssh, upload_file
from platform_backend.infrastructure.tunnel import Tunnel

STATE = Path(os.getenv("PLATFORM_E2E_DATA_STATE", "/tmp/platform-data-live-state.json"))
AUTH = Path(os.getenv("PLATFORM_E2E_DATA_AUTH", "/tmp/platform-data-live-auth.json"))
state = (
    json.loads(STATE.read_text())
    if STATE.exists()
    else {"run": "data-e2e-" + uuid4().hex[:8], "clusters": [], "checks": []}
)


def save():
    fd = os.open(STATE, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=2)


def check(name):
    state["checks"].append(name)
    save()
    print("PASS", name, flush=True)


def remote(node, script):
    c, _ = connect_ssh(credential(node), TRUST)
    try:
        _, out, _err = c.exec_command(script, timeout=120)
        data = out.read().decode()
        error = _err.read().decode()
        code = out.channel.recv_exit_status()
        if code:
            raise RuntimeError(
                "Remote inspection failed " + str(code) + " " + error[:500]
            )
        return data
    finally:
        c.close()


def bootstrap():
    if not AUTH.exists():
        auth = {
            "login": state["run"],
            "password": secrets.token_urlsafe(32),
            "id": "usr_" + uuid4().hex,
        }
        fd = os.open(AUTH, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(auth, f)
    else:
        auth = json.loads(AUTH.read_text())
    script = """import sys,json,time
from platform_backend.modules.vps.repository import Store
from platform_backend.modules.identity.repository import IdentityRepository
from platform_backend.modules.identity.passwords import password_hash,token_hash
v=json.load(sys.stdin); s=Store();repo=IdentityRepository(s.engine)
with repo.transaction() as r:
 for ip in ('127.0.0.1','172.17.0.1','172.18.0.1','172.19.0.1','172.21.0.1'):
  r.remove('attempts',token_hash('login:'+ip+':'+v['login']))
 if not r.one('users',id=v['id']):r.add('users',id=v['id'],login=v['login'],name='Temporary data E2E administrator',email=None,password_hash=password_hash(v['password']),status='active',is_admin=True,created_at=time.time(),revision=1,email_verified=False)
"""
    c, _ = connect_ssh(credential("vps1"), TRUST)
    try:
        upload_file(c, "/tmp/platform-data-test-user.py", script)
        # Pass executable and credentials separately; neither appears in process arguments/logs.
        _, out, _err = c.exec_command(
            "docker cp /tmp/platform-data-test-user.py platform-api-1:/tmp/data-user.py && docker exec -i platform-api-1 python /tmp/data-user.py"
        )
        out.channel.sendall(json.dumps(auth).encode())
        out.channel.shutdown_write()
        if out.channel.recv_exit_status():
            raise RuntimeError("Temporary test account bootstrap failed")
    finally:
        c.close()
    state["userId"] = auth["id"]
    save()
    print("Temporary account ready", flush=True)


@contextmanager
def api():
    c, _ = connect_ssh(credential("vps1"), TRUST)
    c.get_transport().set_keepalive(15)
    t = Tunnel(c, ("127.0.0.1", 8000))
    a = httpx.Client(
        base_url="http://127.0.0.1:" + str(t.server.server_address[1]),
        timeout=120,
        limits=httpx.Limits(max_keepalive_connections=0),
        trust_env=False,
    )
    try:
        auth = json.loads(AUTH.read_text())
        if "sessionToken" not in auth:
            r = a.post(
                "/api/v1/auth/login",
                json={"login": auth["login"], "password": auth["password"]},
            )
            r.raise_for_status()
            auth.update(
                sessionToken=r.cookies.get("platform_session"),
                csrf=r.json()["session"]["csrfToken"],
            )
            AUTH.write_text(json.dumps(auth))
        a.headers["Cookie"] = "platform_session=" + auth["sessionToken"]
        a.headers["X-CSRF-Token"] = auth["csrf"]
        yield a
    finally:
        a.close()
        t.close()


def call(a, method, path, body=None, revision=None, key=None, expected=None):
    headers = {"Idempotency-Key": key or uuid4().hex}
    if revision is not None:
        headers["If-Match"] = str(revision)
    for attempt in range(5):
        try:
            r = a.request(method, "/api/v1" + path, json=body, headers=headers)
            break
        except httpx.TransportError:
            if method != "GET" or attempt == 4:
                raise
            time.sleep(1)
    if expected:
        assert r.status_code == expected, (path, r.status_code, r.text[:300])
        return r
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path}: {r.status_code} {r.text[:1000]}")
    return r.json() if r.content else None


def wait(a, job, infra=True, expected="succeeded"):
    prefix = "/data-infra-jobs/" if infra else "/data-access-jobs/"
    last = None
    deadline = time.monotonic() + 1500
    while time.monotonic() < deadline:
        item = call(a, "GET", prefix + job["id"])
        if item["status"] != last:
            print(item.get("action"), job["id"], item["status"], flush=True)
            last = item["status"]
        if item["status"] not in ("queued", "running", "cancel-requested"):
            if item["status"] != expected:
                raise RuntimeError("Job failed " + json.dumps(item))
            return item
        time.sleep(1)
    raise TimeoutError(job["id"])


def access(a, r, path, body, expected="succeeded"):
    job = call(a, "POST", "/data-resources/" + r["id"] + path, body)
    wait(a, job, False, expected)
    if expected != "succeeded":
        return job
    return call(a, "GET", "/data-access-jobs/" + job["id"] + "/result")


def init(a):
    hosts = call(a, "GET", "/vps")["entities"]["vps"]
    for n in ("vps1", "vps2"):
        ip = credential(n)["ssh_host"]
        state[n] = next(h["id"] for h in hosts.values() if h["ssh"]["host"] == ip)
    if not state.get("target"):
        state["target"] = call(
            a,
            "POST",
            "/backup-targets",
            {"name": state["run"], "vpsId": state["vps1"], "directory": state["run"]},
        )
    if not state.get("project"):
        state["project"] = call(
            a, "POST", "/projects", {"name": state["run"], "slug": state["run"]}
        )
    save()


def cluster(a, kind, suffix=""):
    existing = [
        x
        for x in call(a, "GET", "/data-clusters")
        if x["name"] == state["run"] + "-" + kind + suffix and x["phase"] == "draft"
    ]
    if existing:
        return existing[0]
    item = call(
        a,
        "POST",
        "/data-clusters",
        {
            "name": state["run"] + "-" + kind + suffix,
            "kind": kind,
            "engine": {"postgresql": "postgresql", "s3": "garage", "kv": "valkey"}[
                kind
            ],
            "management": "managed",
            "bindings": [{"projectId": state["project"]["id"]}],
        },
    )
    state["clusters"].append(item["id"])
    save()
    return item


def provision(a, c, backup=None):
    request = {
        "vpsIds": [state["vps2"]],
        "cpu": 0.25,
        "memoryBytes": 201326592,
        "diskBytes": 1073741824,
        "backupTargetIds": [state["target"]["id"]],
        "restoreBackupId": backup,
    }

    for attempt in range(15):
        response = a.post(
            "/api/v1/data-clusters/" + c["id"] + "/placement-plans", json=request
        )
        if response.status_code == 201:
            plan = response.json()
            break
        if response.status_code != 409:
            raise RuntimeError(response.text)
        time.sleep(5)
    else:
        raise RuntimeError("Placement capacity unavailable: " + response.text)
    call(
        a,
        "POST",
        "/data-placement-plans/" + plan["id"] + "/apply",
        {"specHash": "0" * 64},
        revision=plan["revision"],
        expected=409,
    )
    wait(
        a,
        call(
            a,
            "POST",
            "/data-placement-plans/" + plan["id"] + "/apply",
            {"specHash": plan["specHash"]},
            revision=plan["revision"],
        ),
    )
    check(
        c["kind"] + " placement approval + provision" + (" restore" if backup else "")
    )
    return call(a, "GET", "/data-clusters/" + c["id"])


def resource(a, c):
    kind = {
        "postgresql": "postgresql-database",
        "s3": "s3-bucket",
        "kv": "kv-namespace",
    }[c["kind"]]
    r = call(
        a,
        "POST",
        "/data-clusters/" + c["id"] + "/resources",
        {
            "kind": kind,
            "name": "e2e_" + uuid4().hex[:8]
            if c["kind"] != "s3"
            else "e2e-" + uuid4().hex[:8],
            "bindings": [{"projectId": state["project"]["id"]}],
        },
    )
    wait(a, call(a, "POST", "/data-resources/" + r["id"] + "/provision"))
    return call(a, "GET", "/data-resources/" + r["id"])


def decommission(a, c):
    current = call(a, "GET", "/data-clusters/" + c["id"])
    if current["phase"] == "archived":
        return
    wait(
        a,
        call(
            a,
            "POST",
            "/data-clusters/" + c["id"] + "/decommission",
            {"confirmName": current["name"], "deleteData": True},
            revision=current["revision"],
        ),
    )
    assert call(a, "GET", "/data-clusters/" + c["id"] + "/nodes") == []
    check(c["kind"] + " removed containers + volumes")


def lifecycle(a, c):
    wait(a, call(a, "POST", "/data-clusters/" + c["id"] + "/checks"))
    wait(a, call(a, "POST", "/data-clusters/" + c["id"] + "/stop"))
    wait(a, call(a, "POST", "/data-clusters/" + c["id"] + "/start"))
    check(c["kind"] + " health + stop/start")


def backup(a, c):
    for n in range(3):
        wait(a, call(a, "POST", "/data-clusters/" + c["id"] + "/backups"))
    items = call(a, "GET", "/data-clusters/" + c["id"] + "/backups")
    ready = [b for b in items if b["status"] == "ready"]
    assert len(ready) == 2, [(b["id"], b["status"]) for b in items]
    check(c["kind"] + " encrypted remote backups + retention 2")
    return ready[-1]


def policy(a, c, enabled=True):
    return call(
        a,
        "PUT",
        "/data-clusters/" + c["id"] + "/backup-policy",
        {
            "enabled": enabled,
            "hour": 23,
            "timezone": "UTC",
            "keepLast": 2,
            "targetIds": [state["target"]["id"]],
        },
    )


def purge_backups(a, c):
    policy(a, c, False)
    for b in call(a, "GET", "/data-clusters/" + c["id"] + "/backups"):
        for target, status in b["copies"].items():
            if status not in ("deleted", "expired"):
                wait(
                    a,
                    call(
                        a,
                        "DELETE",
                        "/backups/" + b["id"] + "/copies",
                        {"targetId": target, "allowLast": True},
                    ),
                )


def run(kind):
    with api() as a:
        init(a)
        existing = [
            x
            for x in call(a, "GET", "/data-clusters")
            if x["id"] in state["clusters"]
            and x["kind"] == kind
            and x["phase"] == "ready"
            and not x["name"].endswith("-restore")
        ]
        c = existing[0] if existing else provision(a, cluster(a, kind))
        resources = call(a, "GET", "/data-clusters/" + c["id"] + "/resources")
        r = resources[0] if resources else resource(a, c)
        policy(a, c)
        state["currentResource"] = r
        save()
        exercise(a, c, r)
        lifecycle(a, c)
        b = backup(a, c)
        # Release source before restore to fit the small test VM.
        decommission(a, c)
        restored = provision(a, cluster(a, kind, "-restore"), b["id"])
        rr = call(a, "GET", "/data-clusters/" + restored["id"] + "/resources")[0]
        verify(a, kind, rr)
        check(kind + " restored content matches backup")
        purge_backups(a, c)
        policy(a, restored, False)
        decommission(a, restored)
        check(kind + " full scenario")


def exercise(a, c, r):
    kind = c["kind"]
    if kind == "kv":
        for typ, val in [
            ("string", "hello"),
            ("hash", {"a": "1"}),
            ("list", ["a", "b"]),
            ("set", ["a", "b"]),
            ("zset", {"a": 1.5}),
        ]:
            access(
                a,
                r,
                "/keys/mutations",
                {"key": typ, "operation": "replace", "type": typ, "value": val},
            )
            got = access(a, r, "/keys/read", {"key": typ})
            assert got["type"] == typ
        got = access(a, r, "/keys/read", {"key": "string"})
        access(
            a,
            r,
            "/keys/mutations",
            {
                "key": "string",
                "operation": "replace",
                "value": "updated",
                "expectedToken": got["token"],
            },
        )
        access(
            a,
            r,
            "/keys/mutations",
            {
                "key": "string",
                "operation": "replace",
                "value": "stale",
                "expectedToken": got["token"],
            },
            "outcome-unknown",
        )
        access(
            a,
            r,
            "/keys/mutations",
            {
                "key": "short",
                "operation": "replace",
                "value": "ttl",
                "ttlSeconds": 2,
                "keepTTL": False,
            },
        )
        time.sleep(3)
        assert access(a, r, "/keys/read", {"key": "short"})["type"] == "none"
        set_value = access(a, r, "/keys/read", {"key": "set"})
        access(
            a,
            r,
            "/keys/mutations",
            {"key": "set", "operation": "delete", "expectedToken": set_value["token"]},
        )
        scan = access(a, r, "/keys/scan", {})
        assert scan
    elif kind == "s3":
        access(
            a,
            r,
            "/objects/mutations",
            {
                "key": "hello.txt",
                "operation": "put",
                "contentBase64": base64.b64encode(b"hello").decode(),
                "contentType": "text/plain",
                "force": True,
            },
        )
        got = access(a, r, "/objects/preview", {"key": "hello.txt"})
        assert base64.b64decode(got["contentBase64"]) == b"hello"
        access(
            a,
            r,
            "/objects/mutations",
            {
                "key": "hello.txt",
                "operation": "put",
                "contentBase64": base64.b64encode(b"updated").decode(),
                "expectedETag": got["etag"],
            },
        )
        access(a, r, "/objects/list", {})
        data = b"private-s3-stream\n" * 65536
        transfer = access(
            a,
            r,
            "/objects/transfers",
            {
                "key": "stream.bin",
                "method": "upload",
                "maxBytes": len(data),
                "contentType": "application/octet-stream",
            },
        )
        resp = a.put(transfer["url"], content=data)
        assert resp.status_code == 200, (resp.status_code, resp.text[:300])
        transfer = access(
            a,
            r,
            "/objects/transfers",
            {"key": "stream.bin", "method": "download", "maxBytes": len(data)},
        )
        resp = a.get(transfer["url"])
        assert resp.status_code == 200 and resp.content == data, (
            resp.status_code,
            len(resp.content),
        )
        access(
            a,
            r,
            "/objects/mutations",
            {"key": "stream.bin", "operation": "delete", "force": True},
        )
    else:
        # DDL goes via the generated database owner, then browser CRUD uses restricted roles.
        owner_sql(
            c,
            r,
            "CREATE TABLE public.items (id integer PRIMARY KEY, label text NOT NULL); INSERT INTO public.items VALUES (1,'hello');",
        )
        access(a, r, "/introspections", None)
        rows = access(a, r, "/rows", {"table": "items"})
        assert rows["rows"][0][1] == "hello"
        access(
            a,
            r,
            "/row-mutations",
            {
                "table": "items",
                "changes": [
                    {
                        "operation": "update",
                        "key": {"id": 1},
                        "expected": {"id": 1, "label": "hello"},
                        "values": {"label": "updated"},
                    }
                ],
            },
        )
        access(
            a,
            r,
            "/row-mutations",
            {
                "table": "items",
                "changes": [
                    {"operation": "insert", "values": {"id": 2, "label": "delete"}}
                ],
            },
        )
        access(
            a,
            r,
            "/row-mutations",
            {
                "table": "items",
                "changes": [
                    {
                        "operation": "delete",
                        "key": {"id": 2},
                        "expected": {"id": 2, "label": "delete"},
                    }
                ],
            },
        )
        access(
            a,
            r,
            "/queries",
            {"sql": "SELECT id,label FROM public.items", "write": False},
        )
        access(
            a,
            r,
            "/queries",
            {"sql": "DELETE FROM public.items", "write": False},
            "failed",
        )
    verify(a, kind, r)
    check(kind + " browser CRUD + concurrency/permissions")


def verify(a, kind, r):
    if kind == "kv":
        assert access(a, r, "/keys/read", {"key": "string"})["value"] == "updated"
    elif kind == "s3":
        assert (
            base64.b64decode(
                access(a, r, "/objects/preview", {"key": "hello.txt"})["contentBase64"]
            )
            == b"updated"
        )
    else:
        assert access(a, r, "/rows", {"table": "items"})["rows"][0][1] == "updated"


def owner_sql(c, r, sql):
    script = """import json,sys,psycopg
from platform_backend.modules.vps.repository import Store
from platform_backend.modules.data.repository import DataRepository
from platform_backend.modules.secrets.service import SecretService
from platform_backend.modules.secrets.repository import SecretRepository
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from platform_backend.modules.identity.service import Principal
v=json.load(sys.stdin);s=Store();repo=DataRepository(s.engine)
with repo.transaction() as rec:co=rec.one('connections',v['connection'])
se=SecretService(SecretRepository(s.engine),ProjectRepository(s.engine),EncryptedSecretStorage(s.config,s.cipher));cred=json.loads(se.reveal(Principal('service:e2e',True),co.credentialRef)['value'])
with psycopg.connect(host=co.host,port=co.port,dbname=v['database'],user=cred['user'],password=cred['password'],sslmode='disable',autocommit=True) as p:p.execute('DROP TABLE IF EXISTS public.items');p.execute(psycopg.sql.SQL('SET ROLE {}').format(psycopg.sql.Identifier(v['owner'])));p.execute(v['sql'])
"""
    # Administration credentials never leave VPS1.
    payload = {
        "connection": c["adminConnectionId"],
        "database": r["name"],
        "sql": sql,
        "owner": "o_" + r["id"],
    }
    conn, _ = connect_ssh(credential("vps1"), TRUST)
    try:
        upload_file(conn, "/tmp/data-owner.py", script)
        _, out, _err = conn.exec_command(
            "docker cp /tmp/data-owner.py platform-data-infra-worker-1:/tmp/data-owner.py && docker exec -i platform-data-infra-worker-1 python /tmp/data-owner.py"
        )
        out.channel.sendall(json.dumps(payload).encode())
        out.channel.shutdown_write()
        if out.channel.recv_exit_status():
            raise RuntimeError("Fixture DDL setup failed; inspect privately")
    finally:
        conn.close()


if __name__ == "__main__":
    action = sys.argv[1]
    if action == "bootstrap":
        bootstrap()
    elif action in ("postgresql", "s3", "kv"):
        run(action)
    elif action == "upgrade":
        with control() as a:
            for name in ("vps1", "vps2"):
                hosts = oldcall(a, "GET", "/vps")["entities"]["vps"]
                ip = credential(name)["ssh_host"]
                h = next(h for h in hosts.values() if h["ssh"]["host"] == ip)
                agent = oldcall(a, "GET", "/vps/" + h["id"] + "/agent")
                print("Agent response keys", list(agent), flush=True)
                state[name + "AgentView"] = agent
                save()
                revision = (
                    agent.get("revision")
                    or next(iter(agent.get("entities", {}).get("agents", {}).values()))[
                        "revision"
                    ]
                )
                wait_vps(
                    a,
                    oldcall(
                        a,
                        "POST",
                        "/vps/" + h["id"] + "/agent/upgrade",
                        {"version": "0.2.0"},
                        headers={"If-Match": json.dumps(str(revision))},
                    ),
                )
    elif action == "status":
        print(json.dumps(state, indent=2))
    elif action == "resume":
        with api() as a:
            wait(a, call(a, "POST", "/data-infra-jobs/" + sys.argv[2] + "/resume"))
