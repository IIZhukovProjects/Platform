"""Synthetic IO only. Production queue, orchestration, encryption and policies are reused."""

import base64
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import hashlib
import io
import json
from pathlib import Path
import tarfile
from types import SimpleNamespace
from agent.src.tasks.backup_storage import BackupStorage, Chunk, Manifest
from platform_backend.common.errors import DomainError
from platform_backend.modules.data.key_search import key_regex


class NativeFixtures:
    def __init__(self):
        self.keys = {}
        self.objects = {}

    def native(self, resource, action, request):
        scope = (resource.clusterId, resource.name)
        if action.startswith("keys."):
            if action == "keys.scan":
                regex = key_regex(request["regex"]) if request.get("regex") else None
                matches = sorted(
                    (k[2], v) for k, v in self.keys.items()
                    if k[:2] == scope and fnmatchcase(k[2], request["pattern"])
                    and (regex is None or regex.search(k[2]))
                )
                cursor = request["cursor"]
                next_cursor = cursor + request["limit"]
                page = matches[cursor:next_cursor]
                names = ["key"]
                rows = [[k] for k, _ in page]
                if request.get("includeValues"):
                    names.extend(("type", "value"))
                    for row, (_, entry) in zip(rows, page):
                        value = entry["value"] if entry["type"] == "string" else None
                        row.extend((entry["type"], value))
                return {
                    "columns": [{"name": name} for name in names],
                    "rows": rows,
                    "cursor": str(next_cursor) if next_cursor < len(matches) else "0",
                    "truncated": next_cursor < len(matches),
                }
            key = (*scope, request["key"])
            value = self.keys.get(key)
            token = (
                hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
                if value
                else None
            )
            if action == "keys.read":
                return {
                    "key": request["key"],
                    "type": value["type"] if value else "none",
                    "value": value["value"] if value else None,
                    "token": token,
                    "ttlMs": value.get("ttlMs", -1) if value else -2,
                    "editable": True,
                    "truncated": False,
                }
            if request.get("expectedToken") != token:
                raise DomainError("conflict", "Key changed; reload before editing")
            if request["operation"] == "delete":
                self.keys.pop(key, None)
            else:
                self.keys[key] = {
                    "type": request["type"],
                    "value": request["value"],
                    "ttlMs": request["ttlSeconds"] * 1000
                    if request.get("ttlSeconds") is not None
                    else -1,
                }
            return {"affectedRows": 1}
        if action == "objects.list":
            prefix = request["prefix"]
            entries = {}
            for (cluster, bucket, key), entry in self.objects.items():
                if (cluster, bucket) != scope or not key.startswith(prefix):
                    continue
                folder, delimiter, _ = key[len(prefix):].partition("/")
                if delimiter:
                    name = prefix + folder + "/"
                    entries[name] = [name, None, None, None, "prefix"]
                elif key != prefix or entry["body"]:
                    entries[key] = [key, str(len(entry["body"])), entry["etag"], "2026-11-05T00:00:00Z", "object"]
            cursor = int(request.get("cursor") or 0)
            end = cursor + request["limit"]
            return {
                "columns": [
                    {"name": n} for n in ("key", "size", "etag", "modifiedAt", "kind")
                ],
                "rows": [entries[k] for k in sorted(entries)[cursor:end]],
                "truncated": end < len(entries),
                "cursor": str(end) if end < len(entries) else None,
            }
        key = (*scope, request["key"])
        value = self.objects.get(key)
        if action == "objects.preview":
            if value is None:
                raise DomainError("not_found", "Object not found")
            return {
                "key": request["key"],
                "contentBase64": base64.b64encode(
                    value["body"][: request["limitBytes"]]
                ).decode(),
                "contentType": value["type"],
                "size": len(value["body"]),
                "etag": value["etag"],
                "truncated": len(value["body"]) > request["limitBytes"],
            }
        if action == "objects.transfer":
            if request["method"] == "download" and value:
                return {
                    "url": "data:"
                    + value["type"]
                    + ";base64,"
                    + base64.b64encode(value["body"]).decode(),
                    "method": "GET",
                    "expiresIn": 600,
                }
            raise DomainError(
                "invalid_input",
                "Mock uploads use objects/mutations; signed multipart is external IO",
            )
        if not request["force"] and (
            not value or value["etag"] != request.get("expectedETag")
        ):
            raise DomainError(
                "conflict", "Object changed or requires explicit overwrite"
            )
        if request["operation"] == "delete":
            self.objects.pop(key, None)
        else:
            body = base64.b64decode(request["contentBase64"], validate=True)
            self.objects[key] = {
                "body": body,
                "type": request["contentType"],
                "etag": hashlib.md5(body).hexdigest(),
                "metadata": {},
            }
        return {"affectedRows": 1}


class Boto:
    def __init__(self, fixtures, cluster):
        self.fixtures = fixtures
        self.cluster = cluster

    def close(self):
        pass

    def get_paginator(self, name):
        return self

    def paginate(self, Bucket):
        yield {
            "Contents": [
                {"Key": k[2], "Size": len(v["body"]), "ETag": v["etag"]}
                for k, v in self.fixtures.objects.items()
                if k[:2] == (self.cluster, Bucket)
            ]
        }

    def get_object(self, Bucket, Key, IfMatch=None):
        from botocore.exceptions import ClientError

        try:
            value = self.fixtures.objects[(self.cluster, Bucket, Key)]
        except KeyError:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject") from None
        if IfMatch and IfMatch != value["etag"]:
            raise DomainError("conflict", "Object changed during backup")
        return {
            "Body": io.BytesIO(value["body"]),
            "ContentLength": len(value["body"]),
            "ContentType": value["type"],
            "Metadata": value.get("metadata", {}),
        }

    def put_object(
        self,
        Bucket,
        Key,
        Body,
        ContentType="application/octet-stream",
        IfNoneMatch=None,
    ):
        from botocore.exceptions import ClientError

        if IfNoneMatch == "*" and (self.cluster, Bucket, Key) in self.fixtures.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.fixtures.objects[(self.cluster, Bucket, Key)] = {
            "body": Body,
            "type": ContentType,
            "etag": hashlib.md5(Body).hexdigest(),
            "metadata": {},
        }
        return {}

    def list_objects_v2(self, Bucket, Prefix="", MaxKeys=1000):
        rows = [
            {"Key": k[2], "Size": len(v["body"])}
            for k, v in sorted(self.fixtures.objects.items())
            if k[:2] == (self.cluster, Bucket) and k[2].startswith(Prefix)
        ]
        return {"Contents": rows[:MaxKeys], "IsTruncated": len(rows) > MaxKeys}

    def delete_objects(self, Bucket, Delete):
        for entry in Delete["Objects"]:
            self.fixtures.objects.pop((self.cluster, Bucket, entry["Key"]), None)
        return {}

    def upload_fileobj(self, body, bucket, key, ExtraArgs, Config):
        data = body.read()
        self.fixtures.objects[(self.cluster, bucket, key)] = {
            "body": data,
            "type": ExtraArgs["ContentType"],
            "etag": hashlib.md5(data).hexdigest(),
            "metadata": ExtraArgs["Metadata"],
        }


class Administration:
    def __init__(self, fixtures):
        self.fixtures = fixtures
        self.kv = SimpleNamespace(client=self.kv_client)

    def kv_client(self, *args):
        connection = args[0]
        return RedisFixtureClient(self.fixtures, connection.clusterId)

    def postgres(self, connection, *args, **kwargs):
        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def execute(self, query, *args):
                return SimpleNamespace(
                    fetchone=lambda: (
                        (connection.host,) if "inet_server_addr" in query else (1,)
                    )
                )

        return Connection()

    def create_database(self, *args):
        pass

    def garage_bucket(self, *args):
        return {"id": "mock-bucket"}

    def postgres_grant(self, connection, credential, resource, login, password, access):
        return {"user": login, "password": password}

    def kv_grant(
        self, connection, credential, resource, login, password, access, **kwargs
    ):
        return {"user": login, "password": password, "sentinelPassword": "synthetic"}

    def garage_grant(self, connection, credential, resource, name, access):
        return {"accessKeyId": "mock-" + name, "secretAccessKey": "synthetic-s3-secret"}

    def revoke(self, *args):
        pass

    def garage(self, *args, **kwargs):
        return {"status": "healthy"}


class Agents:
    def __init__(self, root, fixtures, browser):
        self.root = Path(root)
        self.fixtures = fixtures
        self.browser = browser
        self.exports = {}
        self.layouts = {}

    def storage(self, vps):
        return BackupStorage(self.root / vps)

    def call(self, node, action, payload, ctx, step):
        if action == "garage":
            op = payload["operation"]
            if op == "GetClusterStatus":
                return {
                    "nodes": [
                        {
                            "id": hashlib.sha256(node.instanceId.encode()).hexdigest(),
                            "isUp": True,
                        }
                    ]
                }
            if op == "GetClusterLayout":
                return {"version": self.layouts.get(node.clusterId, 0)}
            if op == "ApplyClusterLayout":
                self.layouts[node.clusterId] = 1
            return {}
        if action == "inspect":
            return {
                "services": [
                    {"service": "database", "state": "running", "health": "healthy"}
                ]
            }
        if action == "snapshot":
            out = io.BytesIO()
            data = json.dumps(
                {
                    "databases": {
                        name: rows
                        for (cluster, name), rows in self.browser.tables.items()
                        if cluster == node.clusterId
                    },
                    "keys": [
                        [k[1], k[2], v]
                        for k, v in self.fixtures.keys.items()
                        if k[0] == node.clusterId
                    ],
                }
            ).encode()
            with tarfile.open(fileobj=out, mode="w:gz") as tar:
                info = tarfile.TarInfo("mock.json")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            self.exports[payload["snapshotId"]] = out.getvalue()
        if action == "restore":
            root = self.storage(node.vpsId).path("restore", payload["snapshotId"])
            manifest = json.loads((root / "manifest.json").read_text())
            data = b"".join(
                (root / str(e["index"])).read_bytes() for e in manifest["chunks"]
            )
            with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                values = json.load(tar.extractfile("mock.json"))
            for name, rows in values["databases"].items():
                self.browser.tables[(node.clusterId, name)] = rows
            for namespace, key, value in values["keys"]:
                self.fixtures.keys[(node.clusterId, namespace, key)] = value
        if action == "remove-snapshot":
            self.exports.pop(payload["snapshotId"], None)
        return {"applied": True}

    def export(self, node, snapshot):
        yield self.exports[snapshot]

    def upload(self, target, backup, index, data, restore=False):
        folder = "restore" if restore else target.directory
        self.storage(target.vpsId).put(
            folder,
            backup,
            index,
            Chunk(
                contentBase64=base64.b64encode(data).decode(),
                sha256=hashlib.sha256(data).hexdigest(),
            ),
        )

    def publish(self, target, backup, chunks, restore=False):
        self.storage(target.vpsId).publish(
            "restore" if restore else target.directory, backup, Manifest(chunks=chunks)
        )

    def read(self, target, backup, index):
        return (
            self.storage(target.vpsId).path(target.directory, backup) / str(index)
        ).read_bytes()

    def remove(self, target, backup):
        import shutil

        root = self.storage(target.vpsId).path(target.directory, backup)
        if root.exists():
            shutil.rmtree(root)


class RedisFixtureClient:
    def __init__(self, fixtures, cluster):
        self.fixtures = fixtures
        self.cluster = cluster
        self.connection_pool = SimpleNamespace(disconnect=lambda: None)

    def ping(self):
        return True

    def close(self):
        pass

    def config_set(self, *args):
        pass

    def info(self, *args):
        return {"aof_rewrite_in_progress": 0}

    def scan_iter(self, match, count):
        prefix = match[:-1]
        return iter(
            (namespace + ":" + key).encode()
            for cluster, namespace, key in self.fixtures.keys
            if cluster == self.cluster and (namespace + ":" + key).startswith(prefix)
        )

    def dump(self, key):
        namespace, suffix = key.decode().split(":", 1)
        value = self.fixtures.keys.get((self.cluster, namespace, suffix))
        return json.dumps(value).encode() if value else None

    def pexpiretime(self, key):
        return -1

    def restore(self, key, ttl, payload, replace):
        namespace, suffix = key.decode().split(":", 1)
        self.fixtures.keys[(self.cluster, namespace, suffix)] = json.loads(payload)


class LogicalFixture:
    def __init__(self, browser):
        self.browser = browser

    def archive(self, resources, get_connection, writer, ctx):
        data = json.dumps(
            {
                r.name: self.browser.tables.get(
                    (r.clusterId, r.name), self.browser.rows
                )
                for r in resources
            }
        ).encode()
        writer.write(len(data).to_bytes(8, "big"))
        writer.write(data)

    def restore_archive(self, reader, get_destination, ctx):
        size = int.from_bytes(reader.read(8), "big")
        data = json.loads(reader.read(size))
        for name, rows in data.items():
            resource, connection, credential = get_destination(name)
            self.browser.tables[(resource.clusterId, name)] = rows
