"""Real three-host Patroni/etcd acceptance; stop only our test primary container."""

import json
import os
import time

os.environ.setdefault("PLATFORM_E2E_DATA_STATE", "/tmp/platform-exports-state.json")
os.environ.setdefault("PLATFORM_E2E_DATA_AUTH", "/tmp/platform-exports-auth.json")
import e2e_backup_exports as exports
import e2e_data as e

SQL = """import sys,json,psycopg
from platform_backend.modules.vps.repository import Store
from platform_backend.modules.data.repository import DataRepository
from platform_backend.modules.secrets.service import SecretService
from platform_backend.modules.secrets.repository import SecretRepository
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from platform_backend.modules.identity.service import Principal
v=json.load(sys.stdin);s=Store();r=DataRepository(s.engine)
with r.transaction() as records:
 c=records.one('clusters',v['cluster']);co=records.one('connections',c.adminConnectionId)
se=SecretService(SecretRepository(s.engine),ProjectRepository(s.engine),EncryptedSecretStorage(s.config,s.cipher));cred=json.loads(se.reveal(Principal('service:e2e',True),co.credentialRef)['value'])
result={'primary':None,'streaming':0,'nodes':[]}
try:
 with psycopg.connect(host=','.join([co.host,*co.fallbackHosts]),port=co.port,user=cred['user'],password=cred['password'],dbname=v['database'],sslmode='disable',connect_timeout=3,target_session_attrs='read-write',autocommit=True) as p:
  result['primary']=p.execute('SELECT host(inet_server_addr())').fetchone()[0]
  result['streaming']=p.execute("SELECT count(*) FROM pg_stat_replication WHERE state='streaming' AND replay_lsn >= pg_current_wal_lsn()").fetchone()[0]
except psycopg.Error:pass
for node in v['nodes']:
 entry={'address':node['address'],'vpsId':node['vpsId'],'reachable':False}
 try:
  with psycopg.connect(host=node['address'],port=node['port'],user=cred['user'],password=cred['password'],dbname=v['database'],sslmode='disable',connect_timeout=3,autocommit=True) as p:
   entry.update(reachable=True,replica=p.execute('SELECT pg_is_in_recovery()').fetchone()[0],rows=p.execute('SELECT id,label FROM public.items ORDER BY id').fetchall())
 except psycopg.Error:pass
 result['nodes'].append(entry)
print(json.dumps(result))
"""


def status(c, r, nodes):
    conn, _ = e.connect_ssh(e.credential("vps1"), e.TRUST)
    try:
        e.upload_file(conn, "/tmp/platform-ha-observe.py", SQL)
        _, out, _err = conn.exec_command(
            "docker cp /tmp/platform-ha-observe.py platform-data-infra-worker-1:/tmp/ha-observe.py && docker exec -i platform-data-infra-worker-1 python /tmp/ha-observe.py",
            timeout=90,
        )
        out.channel.sendall(
            json.dumps(
                {"cluster": c["id"], "database": r["name"], "nodes": nodes}
            ).encode()
        )
        out.channel.shutdown_write()
        data = out.read()
        if out.channel.recv_exit_status():
            raise RuntimeError("HA observer failed; inspect privately")
        return json.loads(data)
    finally:
        conn.close()


def command(a, node, argv):
    response = e.call(
        a,
        "POST",
        "/vps/" + node["vpsId"] + "/commands",
        {"argv": argv, "timeoutSeconds": 120},
    )
    return e.wait_vps(a, response)


def wait_condition(c, r, nodes, predicate, description, deadline=240):
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        result = status(c, r, nodes)
        print(description, json.dumps(result), flush=True)
        if predicate(result):
            return result
        time.sleep(4)
    raise RuntimeError("HA condition timed out: " + description)


def quorum(a, c, r, nodes):
    before = status(c, r, nodes)
    leader = next(node for node in nodes if node["address"] == before["primary"])
    names = [
        "pd-" + leader["instanceId"] + "-" + name
        for name in ("postgres", "proxy", "etcd")
    ]
    e.state["stoppedStack"] = leader
    e.save()
    command(a, leader, ["docker", "stop", "--time", "5", *names])
    wait_condition(
        c,
        r,
        nodes,
        lambda s: (
            bool(s["primary"])
            and s["primary"] != before["primary"]
            and sum(node["reachable"] for node in s["nodes"]) == 2
        ),
        "PG and etcd quorum after losing whole primary DB stack",
    )
    e.access(
        a,
        r,
        "/queries",
        {"sql": "INSERT INTO public.items VALUES (3,'two-node-quorum')", "write": True},
    )
    assert e.access(a, r, "/rows", {"table": "items"})["rows"][-1] == [
        "3",
        "two-node-quorum",
    ]
    e.check("PostgreSQL HA: two remaining VPS keep etcd quorum and accept writes")
    command(a, leader, ["docker", "start", *reversed(names)])
    expected = [[1, "before-failover"], [2, "after-failover"], [3, "two-node-quorum"]]
    wait_condition(
        c,
        r,
        nodes,
        lambda s: (
            s["streaming"] == 2
            and all(node.get("rows") == expected for node in s["nodes"])
        ),
        "whole DB stack rejoins",
        360,
    )
    e.state.pop("stoppedStack", None)
    e.save()
    e.wait(a, e.call(a, "POST", "/data-clusters/" + c["id"] + "/checks"))
    e.wait(a, e.call(a, "POST", "/data-clusters/" + c["id"] + "/backups"))
    e.check(
        "PostgreSQL HA: full DB stack returned and second-election backup succeeded"
    )


def run():
    with e.api() as a:
        # Execute only after export acceptance, never concurrently reserve the small VPS1 source.
        end = time.monotonic() + 1800
        while not e.state.get("exportAcceptanceComplete") and time.monotonic() < end:
            time.sleep(3)
            e.state.update(json.loads(e.STATE.read_text()))
        assert e.state.get("exportAcceptanceComplete")
        ids = [e.state[k]["id"] for k in ("localTarget", "remoteTarget", "s3Target")]
        if not e.state.get("haCluster"):
            c = e.call(
                a,
                "POST",
                "/data-clusters",
                {
                    "name": e.state["run"] + "-ha",
                    "kind": "postgresql",
                    "engine": "postgresql",
                    "management": "managed",
                    "profile": "ha",
                    "bindings": [{"projectId": e.state["project"]["id"]}],
                },
            )
            e.state["haCluster"] = c["id"]
            e.state["clusters"].append(c["id"])
            e.save()
        c = e.call(a, "GET", "/data-clusters/" + e.state["haCluster"])
        if c["phase"] == "draft":
            body = {
                "vpsIds": [e.state[k] for k in ("vps1", "vps2", "vps3")],
                "cpu": 0.5,
                "memoryBytes": 201326592,
                "diskBytes": 1073741824,
                "backupTargetIds": ids,
            }
            for i in range(30):
                response = a.post(
                    "/api/v1/data-clusters/" + c["id"] + "/placement-plans", json=body
                )
                if response.status_code == 201:
                    p = response.json()
                    break
                if response.status_code != 409:
                    raise RuntimeError(response.text)
                time.sleep(5)
            else:
                raise RuntimeError("HA placement capacity: " + response.text)
            job = e.call(
                a,
                "POST",
                "/data-placement-plans/" + p["id"] + "/apply",
                {"specHash": p["specHash"]},
                revision=p["revision"],
            )
            e.state["haApply"] = job["id"]
            e.save()
            e.wait(a, job)
        c = e.call(a, "GET", "/data-clusters/" + c["id"])
        nodes = e.call(a, "GET", "/data-clusters/" + c["id"] + "/nodes")
        if not e.state.get("haResource"):
            r = e.resource(a, c)
            e.state["haResource"] = r
            e.save()
            e.owner_sql(
                c,
                r,
                "CREATE TABLE public.items (id integer PRIMARY KEY,label text NOT NULL); INSERT INTO public.items VALUES(1,'before-failover');",
            )
        r = e.state["haResource"]
        initial = wait_condition(
            c,
            r,
            nodes,
            lambda s: (
                s["streaming"] == 2
                and sum(n.get("replica", False) for n in s["nodes"]) == 2
                and all(n.get("rows") == [[1, "before-failover"]] for n in s["nodes"])
            ),
            "initial primary + two caught-up replicas",
        )
        e.check("PostgreSQL HA: primary + two streaming replicas on three VPS")
        leader = next(n for n in nodes if n["address"] == initial["primary"])
        container = "pd-" + leader["instanceId"] + "-postgres"
        e.state["stoppedPrimary"] = leader
        e.save()
        command(a, leader, ["docker", "stop", "--time", "5", container])
        wait_condition(
            c,
            r,
            nodes,
            lambda s: bool(s["primary"]) and s["primary"] != initial["primary"],
            "automatic failover with two nodes remaining",
        )
        e.access(
            a,
            r,
            "/queries",
            {
                "sql": "INSERT INTO public.items VALUES (2,'after-failover')",
                "write": True,
            },
        )
        rows = e.access(a, r, "/rows", {"table": "items"})["rows"]
        assert rows == [["1", "before-failover"], ["2", "after-failover"]], rows
        e.check(
            "PostgreSQL HA: stop primary, automatic election, read/write through stable endpoint with two nodes"
        )
        command(a, leader, ["docker", "start", container])
        wait_condition(
            c,
            r,
            nodes,
            lambda s: (
                s["streaming"] == 2
                and all(
                    n.get("rows") == [[1, "before-failover"], [2, "after-failover"]]
                    for n in s["nodes"]
                )
            ),
            "old primary rejoins as replica",
            360,
        )
        e.state.pop("stoppedPrimary", None)
        e.save()
        e.check("PostgreSQL HA: old primary rejoined and all three copies agree")
        e.wait(a, e.call(a, "POST", "/data-clusters/" + c["id"] + "/checks"))
        e.wait(a, e.call(a, "POST", "/data-clusters/" + c["id"] + "/backups"))
        points = e.call(a, "GET", "/data-clusters/" + c["id"] + "/backups")
        point = next(b for b in points if b["status"] == "ready")
        assert set(point["copies"].values()) == {"verified"}
        e.state["haBackup"] = point["id"]
        e.save()
        e.check(
            "PostgreSQL HA backup follows current primary and exports to VPS and S3"
        )
        restore = e.cluster(a, "postgresql", "-ha-backup-restore")
        e.state["haRestore"] = restore["id"]
        e.save()
        restore = exports.plan(a, restore, [e.state["vps3"]], ids, point["id"])
        rr = e.call(a, "GET", "/data-clusters/" + restore["id"] + "/resources")[0]
        assert e.access(a, rr, "/rows", {"table": "items"})["rows"] == [
            ["1", "before-failover"],
            ["2", "after-failover"],
        ]
        e.check(
            "PostgreSQL HA backup restored as single node with pre/post-failover records"
        )
        exports.disable(a, restore, ids)
        e.decommission(a, restore)
        quorum(a, c, r, nodes)
        exports.disable(a, c, ids)
        e.decommission(a, c)
        e.state["haAcceptanceComplete"] = True
        e.save()


if __name__ == "__main__":
    run()
