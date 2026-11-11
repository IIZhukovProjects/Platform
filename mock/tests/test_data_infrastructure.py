"""Full frontend workflows with real services/queues and isolated synthetic IO."""

import base64
from uuid import uuid4

from fastapi.testclient import TestClient

from mock.app import create_app
from mock.tests.test_projects import login


def post(client, path, body=None, revision=None):
    headers = {"Idempotency-Key": uuid4().hex}
    if revision is not None:
        headers["If-Match"] = str(revision)
    response = client.post("/api/v1" + path, json=body, headers=headers)
    assert response.status_code in (200, 201, 202), response.text
    return response.json()


def wait(client, job, infra=True):
    prefix = "/data-infra-jobs/" if infra else "/data-access-jobs/"
    response = client.get("/api/v1" + prefix + job["id"])
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "succeeded", response.text
    return response.json()


def access(client, resource, route, body):
    job = post(client, "/data-resources/" + resource["id"] + route, body)
    wait(client, job, False)
    response = client.get("/api/v1/data-access-jobs/" + job["id"] + "/result")
    assert response.status_code == 200, response.text
    return response.json()


def provision(client, cluster, target, restore=None):
    plan = post(
        client,
        "/data-clusters/" + cluster["id"] + "/placement-plans",
        {
            "vpsIds": ["vps_lectify"],
            "backupTargetIds": [target["id"]],
            "restoreBackupId": restore,
        },
    )
    job = post(
        client,
        "/data-placement-plans/" + plan["id"] + "/apply",
        {"specHash": plan["specHash"]},
        revision=plan["revision"],
    )
    wait(client, job)
    return client.get("/api/v1/data-clusters/" + cluster["id"]).json()


def resource(client, cluster, name, kind):
    item = post(
        client,
        "/data-clusters/" + cluster["id"] + "/resources",
        {"name": name, "kind": kind, "bindings": [{"projectId": "lectify"}]},
    )
    wait(client, post(client, "/data-resources/" + item["id"] + "/provision"))
    return client.get("/api/v1/data-resources/" + item["id"]).json()


def test_kv_create_backup_restore_and_decommission():
    with TestClient(create_app(delay=0)) as client:
        login(client)
        target = post(
            client,
            "/backup-targets",
            {"name": "Repository", "vpsId": "vps_hub", "directory": "native"},
        )
        clusters = client.get("/api/v1/data-clusters").json()
        cluster = next(
            c for c in clusters if c["kind"] == "kv" and c["phase"] == "draft"
        )
        cluster = provision(client, cluster, target)
        assert cluster["phase"] == "ready"
        item = resource(client, cluster, "session", "kv-namespace")
        access(
            client,
            item,
            "/keys/mutations",
            {"key": "token", "operation": "replace", "value": "before-backup"},
        )
        read = access(client, item, "/keys/read", {"key": "token"})
        wait(client, post(client, "/data-clusters/" + cluster["id"] + "/backups"))
        backups = client.get(
            "/api/v1/data-clusters/" + cluster["id"] + "/backups"
        ).json()
        assert len(backups) == 1 and backups[0]["status"] == "ready"
        access(
            client,
            item,
            "/keys/mutations",
            {
                "key": "token",
                "operation": "replace",
                "value": "after-backup",
                "expectedToken": read["token"],
            },
        )
        restored = post(
            client,
            "/data-clusters",
            {
                "name": "Restored KV",
                "kind": "kv",
                "engine": "valkey",
                "management": "managed",
                "bindings": [{"projectId": "lectify"}],
            },
        )
        restored = provision(client, restored, target, backups[0]["id"])
        resources = client.get(
            "/api/v1/data-clusters/" + restored["id"] + "/resources"
        ).json()
        assert (
            access(client, resources[0], "/keys/read", {"key": "token"})["value"]
            == "before-backup"
        )
        assert (
            access(client, item, "/keys/read", {"key": "token"})["value"]
            == "after-backup"
        )
        wait(client, post(client, "/data-clusters/" + cluster["id"] + "/stop"))
        wait(client, post(client, "/data-clusters/" + cluster["id"] + "/start"))
        current = client.get("/api/v1/data-clusters/" + cluster["id"]).json()
        wait(
            client,
            post(
                client,
                "/data-clusters/" + cluster["id"] + "/decommission",
                {"confirmName": current["name"], "deleteData": False},
                revision=current["revision"],
            ),
        )
        assert (
            client.get("/api/v1/data-clusters/" + cluster["id"]).json()["phase"]
            == "archived"
        )
        assert (
            client.get("/api/v1/data-clusters/" + cluster["id"] + "/nodes").json() == []
        )
        assert (
            client.get(
                "/api/v1/data-clusters/" + cluster["id"] + "/backup-policy"
            ).json()[0]["enabled"]
            is False
        )


def test_s3_create_objects_backup_restore():
    with TestClient(create_app(delay=0)) as client:
        login(client)
        target = post(
            client,
            "/backup-targets",
            {"name": "Repository", "vpsId": "vps_hub", "directory": "objects"},
        )
        cluster = next(
            c
            for c in client.get("/api/v1/data-clusters").json()
            if c["kind"] == "s3" and c["phase"] == "draft"
        )
        provision(client, cluster, target)
        item = resource(client, cluster, "pictures", "s3-bucket")
        access(
            client,
            item,
            "/objects/mutations",
            {
                "key": "hello.txt",
                "operation": "put",
                "contentBase64": base64.b64encode(b"hello").decode(),
                "contentType": "text/plain",
                "force": True,
            },
        )
        assert (
            base64.b64decode(
                access(client, item, "/objects/preview", {"key": "hello.txt"})[
                    "contentBase64"
                ]
            )
            == b"hello"
        )
        wait(client, post(client, "/data-clusters/" + cluster["id"] + "/backups"))
        backup = client.get(
            "/api/v1/data-clusters/" + cluster["id"] + "/backups"
        ).json()[0]
        restored = post(
            client,
            "/data-clusters",
            {
                "name": "Restored S3",
                "kind": "s3",
                "engine": "garage",
                "management": "managed",
                "bindings": [{"projectId": "lectify"}],
            },
        )
        provision(client, restored, target, backup["id"])
        resources = client.get(
            "/api/v1/data-clusters/" + restored["id"] + "/resources"
        ).json()
        assert (
            base64.b64decode(
                access(client, resources[0], "/objects/preview", {"key": "hello.txt"})[
                    "contentBase64"
                ]
            )
            == b"hello"
        )


def test_kv_export_and_restore_using_s3_backup_destination():
    with TestClient(create_app(delay=0)) as client:
        login(client)
        disk = post(
            client,
            "/backup-targets",
            {"name": "Disk", "vpsId": "vps_hub", "directory": "s3-export"},
        )
        s3 = next(
            c
            for c in client.get("/api/v1/data-clusters").json()
            if c["kind"] == "s3" and c["phase"] == "draft"
        )
        provision(client, s3, disk)
        bucket = resource(client, s3, "backup-repository", "s3-bucket")
        target = post(
            client,
            "/backup-targets",
            {
                "name": "S3 repository",
                "kind": "s3",
                "resourceId": bucket["id"],
                "prefix": "tests",
            },
        )
        kv = next(
            c
            for c in client.get("/api/v1/data-clusters").json()
            if c["kind"] == "kv" and c["phase"] == "draft"
        )
        provision(client, kv, target)
        item = resource(client, kv, "sessions", "kv-namespace")
        access(
            client,
            item,
            "/keys/mutations",
            {"key": "token", "operation": "replace", "value": "from-s3"},
        )
        wait(client, post(client, "/data-clusters/" + kv["id"] + "/backups"))
        backup = client.get("/api/v1/data-clusters/" + kv["id"] + "/backups").json()[0]
        assert backup["copies"] == {target["id"]: "verified"}
        restored = post(
            client,
            "/data-clusters",
            {
                "name": "KV from S3",
                "kind": "kv",
                "engine": "valkey",
                "management": "managed",
                "bindings": [{"projectId": "lectify"}],
            },
        )
        provision(client, restored, target, backup["id"])
        item = client.get(
            "/api/v1/data-clusters/" + restored["id"] + "/resources"
        ).json()[0]
        assert (
            access(client, item, "/keys/read", {"key": "token"})["value"] == "from-s3"
        )


def test_seeded_backup_examples_are_ready_for_frontend():
    with TestClient(create_app(delay=0)) as client:
        login(client)
        targets = client.get("/api/v1/backup-targets").json()
        assert len(targets) == 3
        assert {t["kind"] for t in targets} == {"vps", "s3"}
        clusters = client.get("/api/v1/data-clusters").json()
        source = next(c for c in clusters if c["name"] == "Demo KV with backups")
        assert source["phase"] == "ready"
        path = "/api/v1/data-clusters/" + source["id"]
        policy = client.get(path + "/backup-policy").json()[0]
        assert policy["enabled"] and policy["keepLast"] == 3
        assert policy["timezone"] == "Europe/Moscow"
        assert set(policy["targetIds"]) == {t["id"] for t in targets}
        assert policy["warnings"]
        backup = client.get(path + "/backups").json()[0]
        assert backup["status"] == "ready"
        assert backup["copies"] == {t["id"]: "verified" for t in targets}
        login(client, "viewer")
        assert client.get("/api/v1/backup-targets").status_code == 403
        assert client.get(path + "/backups").json() == []
