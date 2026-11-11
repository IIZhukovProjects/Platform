"""Live export acceptance, journal IDs only; credentials remain in private auth file."""

import os
import sys
import time

os.environ.setdefault("PLATFORM_E2E_DATA_STATE", "/tmp/platform-exports-state.json")
os.environ.setdefault("PLATFORM_E2E_DATA_AUTH", "/tmp/platform-exports-auth.json")
import e2e_data as e


def choose(a, name):
    return next(
        h["id"]
        for h in e.call(a, "GET", "/vps")["entities"]["vps"].values()
        if h["ssh"]["host"] == e.credential(name)["ssh_host"]
    )


def plan(a, c, vps, target_ids, restore=None, profile=None):
    body = {
        "vpsIds": vps,
        "cpu": 0.25,
        "memoryBytes": 201326592,
        "diskBytes": 1073741824,
        "backupTargetIds": target_ids,
        "restoreBackupId": restore,
    }
    for i in range(24):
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
        raise RuntimeError("Capacity: " + response.text)
    e.wait(
        a,
        e.call(
            a,
            "POST",
            "/data-placement-plans/" + p["id"] + "/apply",
            {"specHash": p["specHash"]},
            revision=p["revision"],
        ),
    )
    return e.call(a, "GET", "/data-clusters/" + c["id"])


def make(a, kind, suffix):
    return e.cluster(a, kind, suffix)


def disable(a, c, targets):
    e.call(
        a,
        "PUT",
        "/data-clusters/" + c["id"] + "/backup-policy",
        {
            "enabled": False,
            "hour": 23,
            "timezone": "UTC",
            "keepLast": 2,
            "targetIds": targets,
        },
    )


def setup(a, storage_vps="vps2"):
    for name in ("vps1", "vps2"):
        e.state[name] = choose(a, name)
    if storage_vps == "vps3":
        e.state["vps3"] = choose(a, "vps3")
    if not e.state.get("project"):
        e.state["project"] = e.call(
            a, "POST", "/projects", {"name": e.state["run"], "slug": e.state["run"]}
        )
    if not e.state.get("localTarget"):
        e.state["localTarget"] = e.call(
            a,
            "POST",
            "/backup-targets",
            {
                "name": "E2E local VPS1",
                "kind": "vps",
                "vpsId": e.state["vps1"],
                "directory": e.state["run"] + "-local",
            },
        )
    if not e.state.get("remoteTarget"):
        e.state["remoteTarget"] = e.call(
            a,
            "POST",
            "/backup-targets",
            {
                "name": "E2E storage disk",
                "kind": "vps",
                "vpsId": e.state[storage_vps],
                "directory": e.state["run"] + "-disk",
            },
        )
    e.save()
    if not e.state.get("s3Cluster"):
        c = make(a, "s3", "-exports")
        e.state["s3Cluster"] = c["id"]
        e.save()
    c = e.call(a, "GET", "/data-clusters/" + e.state["s3Cluster"])
    if c["phase"] == "draft":
        c = plan(a, c, [e.state[storage_vps]], [e.state["remoteTarget"]["id"]])
    if not e.state.get("s3Resource"):
        r = e.resource(a, c)
        e.state["s3Resource"] = r
        e.save()
    if not e.state.get("s3LocalBackupChecked"):
        r = e.state["s3Resource"]
        e.access(
            a,
            r,
            "/objects/mutations",
            {
                "key": "canary.txt",
                "operation": "put",
                "contentBase64": e.base64.b64encode(
                    b"backup-repository-canary"
                ).decode(),
                "force": True,
            },
        )
        e.wait(a, e.call(a, "POST", "/data-clusters/" + c["id"] + "/backups"))
        e.state["s3LocalBackupChecked"] = True
        e.save()
        e.check("S3 cluster exports backup to its own machine")
    if not e.state.get("s3Target"):
        e.state["s3Target"] = e.call(
            a,
            "POST",
            "/backup-targets",
            {
                "name": "E2E S3 export",
                "kind": "s3",
                "resourceId": e.state["s3Resource"]["id"],
                "prefix": "e2e-exports",
            },
        )
        e.save()


def source(a):
    if not e.state.get("pgCluster"):
        c = make(a, "postgresql", "-exports")
        e.state["pgCluster"] = c["id"]
        e.save()
        ids = [e.state[k]["id"] for k in ("localTarget", "remoteTarget", "s3Target")]
        c = plan(a, c, [e.state["vps1"]], ids)
        r = e.resource(a, c)
        e.state["pgResource"] = r
        e.save()
        e.owner_sql(
            c,
            r,
            "CREATE TABLE public.items (id integer PRIMARY KEY,label text NOT NULL); INSERT INTO public.items VALUES(1,'updated');",
        )
    return e.call(a, "GET", "/data-clusters/" + e.state["pgCluster"])


def run(storage_vps="vps2"):
    with e.api() as a:
        setup(a, storage_vps)
        c = source(a)
        ids = [e.state[k]["id"] for k in ("localTarget", "remoteTarget", "s3Target")]
        e.call(
            a,
            "PUT",
            "/data-clusters/" + c["id"] + "/backup-policy",
            {
                "enabled": True,
                "hour": 23,
                "timezone": "UTC",
                "keepLast": 2,
                "targetIds": ids,
            },
        )
        for i in range(3):
            e.wait(a, e.call(a, "POST", "/data-clusters/" + c["id"] + "/backups"))
        backups = e.call(a, "GET", "/data-clusters/" + c["id"] + "/backups")
        ready = sorted(
            [b for b in backups if b["status"] == "ready"], key=lambda b: b["createdAt"]
        )
        assert len(ready) == 2 and all(
            set(b["copies"].values()) == {"verified"} for b in ready
        )
        e.check(
            "PostgreSQL export verified on own VPS, other VPS, S3; retention 2 on all"
        )
        selected = ready[-1]
        e.state["exportBackup"] = selected["id"]
        e.save()
        # Remove disk copies so restoration must read the S3 destination.
        for key in ("localTarget", "remoteTarget"):
            e.wait(
                a,
                e.call(
                    a,
                    "DELETE",
                    "/backups/" + selected["id"] + "/copies",
                    {"targetId": e.state[key]["id"], "allowLast": False},
                ),
            )
        e.decommission(a, c)
        restored = make(a, "postgresql", "-from-s3")
        e.state["restoreCluster"] = restored["id"]
        e.save()
        restored = plan(a, restored, [e.state["vps1"]], ids, selected["id"])
        rr = e.call(a, "GET", "/data-clusters/" + restored["id"] + "/resources")[0]
        e.verify(a, "postgresql", rr)
        e.check("Restore PostgreSQL from S3 after source and both disk copies deleted")
        disable(a, restored, ids)
        e.decommission(a, restored)
        e.state["exportAcceptanceComplete"] = True
        e.save()


if __name__ == "__main__":
    run(sys.argv[1] if len(sys.argv) > 1 else "vps2")
