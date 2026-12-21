"""Daily encrypted restore points, verified copies, per-target retention and new-cluster restore."""

import base64
import hashlib
import json
import os
import tarfile
from types import SimpleNamespace
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from platform_backend.common.errors import DomainError
from platform_backend.modules.data.models import BackupArtifact, Resource
from platform_backend.modules.data.repository import ident, now
from .provisioning import SYSTEM
from .s3 import S3Browser

CHUNK = 4 * 1024 * 1024


class EncryptedWriter:
    def __init__(self, manager, context, backup, targets, key, storage_id):
        self.manager = manager
        self.context = context
        self.backup = backup
        self.targets = targets
        self.key = AESGCM(key)
        self.storage_id = storage_id
        self.buffer = bytearray()
        self.chunks = []
        self.failed = set()

    def write(self, data):
        self.buffer.extend(data)
        while len(self.buffer) >= CHUNK:
            block = bytes(self.buffer[:CHUNK])
            del self.buffer[:CHUNK]
            self.emit(block)
        return len(data)

    def emit(self, block):
        self.context.check()
        index = len(self.chunks)
        nonce = os.urandom(12)
        encrypted = nonce + self.key.encrypt(
            nonce, block, f"{self.backup.id}:{index}".encode()
        )
        entry = {
            "index": index,
            "size": len(encrypted),
            "sha256": hashlib.sha256(encrypted).hexdigest(),
        }
        for target in self.targets:
            if target.id in self.failed:
                continue
            try:
                self.manager.storage.upload(target, self.storage_id, index, encrypted)
            except Exception:
                self.failed.add(target.id)
        if len(self.failed) == len(self.targets):
            raise DomainError("unavailable", "All backup destinations failed")
        self.chunks.append(entry)

    def flush(self):
        if self.buffer:
            self.emit(bytes(self.buffer))
            self.buffer.clear()


class IteratorReader:
    def __init__(self, iterator):
        self.iterator = iter(iterator)
        self.buffer = bytearray()
        self.done = False

    def read(self, size=-1):
        if size < 0:
            size = CHUNK
        while len(self.buffer) < size and not self.done:
            try:
                self.buffer.extend(next(self.iterator))
            except StopIteration:
                self.done = True
        result = bytes(self.buffer[:size])
        del self.buffer[:size]
        return result


class BackupManager:
    def __init__(self, provisioner, networks):
        self.provisioner = provisioner
        self.repository = provisioner.repository
        self.secrets = provisioner.secrets
        self.s3 = S3Browser(networks)
        from .backup_storage import BackupDestinations

        self.storage = BackupDestinations(provisioner, networks)
        from .logical_backup import LogicalPostgreSQL

        self.logical = LogicalPostgreSQL(networks)
        from .logical_kv import LogicalValkey

        self.logical_kv = LogicalValkey(networks)

    def _catalog(self, cluster_id):
        with self.repository.transaction() as records:
            return [
                r
                for r in records.catalog.all("resources")
                if r.clusterId == cluster_id and r.status != "archived"
            ]

    def backup(self, ctx):
        cluster, nodes = self.provisioner.context(ctx)
        with ctx.transaction() as records:
            policy = next(
                (
                    p
                    for p in records.all("policies")
                    if p.clusterId == cluster.id and p.enabled
                ),
                None,
            )
            if not policy:
                raise DomainError("conflict", "Backup policy is disabled")
            targets = [records.one("targets", id) for id in policy.targetIds]
            if any(t.status != "active" for t in targets):
                raise DomainError("conflict", "Backup destination is archived")
        logical_kv = cluster.kind == "kv" and (
            not nodes or ctx.request.get("suspensionLogicalKv") is True
        )
        if not ctx.request.get("backupId"):
            key = os.urandom(32)
            secret = self.secrets.create(
                SYSTEM,
                "Backup encryption key",
                "Platform-managed",
                [],
                base64.b64encode(key).decode(),
            )
            timestamp = now()
            artifact = BackupArtifact(
                id=ident("ba"),
                revision=1,
                createdAt=timestamp,
                updatedAt=timestamp,
                clusterId=cluster.id,
                sourceJobId=ctx.job["id"],
                keyRef=secret.id,
                status="running",
                consistency="best-effort"
                if cluster.kind == "s3" or logical_kv
                else "consistent",
                copies={t.id: "pending" for t in targets},
            )
            with ctx.transaction() as records:
                records.save("backups", artifact, new=True)
            ctx.request["backupId"] = artifact.id
            ctx.save()
        with ctx.transaction() as records:
            artifact = records.one("backups", ctx.request["backupId"])
        if artifact.status == "ready":
            return
        key = base64.b64decode(self.provisioner.secret(artifact.keyRef), validate=True)
        storage_id = artifact.id + "-" + str(ctx.job["fence"])
        writer = EncryptedWriter(self, ctx, artifact, targets, key, storage_id)
        try:
            logical = cluster.kind == "postgresql" and not nodes
            if logical or logical_kv:
                resources = self._catalog(cluster.id)
                if not resources:
                    raise DomainError(
                        "conflict",
                        "Register resources before creating a logical backup",
                    )

                def connection_for(resource):
                    with ctx.transaction() as records:
                        connection = records.catalog.one(
                            "connections",
                            cluster.adminConnectionId or resource.readConnectionId,
                        )
                    return connection, self.provisioner.secret(connection.credentialRef)

                (self.logical if logical else self.logical_kv).archive(
                    resources, connection_for, writer, ctx
                )
            elif cluster.kind == "s3":
                self._s3_archive(cluster, writer, ctx)
            else:
                if not nodes:
                    raise DomainError(
                        "conflict", "Physical backup requires managed nodes"
                    )
                source = nodes[0]
                if cluster.kind == "postgresql" and cluster.profile == "ha":
                    connection, credential = self.provisioner._administration(cluster)
                    # libpq identifies current leader, independent of the original primary.
                    with self.provisioner.admin.postgres(
                        connection, credential
                    ) as conn:
                        address = conn.execute(
                            "SELECT host(inet_server_addr())"
                        ).fetchone()[0]
                    source = next(n for n in nodes if n.address == address)
                payload = {
                    "snapshotId": artifact.id,
                    "kind": cluster.kind,
                    "address": source.address
                    if cluster.kind == "postgresql" and cluster.profile == "ha"
                    else "127.0.0.1",
                    "port": source.port
                    if cluster.profile != "single" or cluster.kind == "kv"
                    else 5432,
                }
                self.provisioner.agents.call(
                    source, "snapshot", payload, ctx, "snapshot"
                )
                for block in self.provisioner.agents.export(source, artifact.id):
                    writer.write(block)
            writer.flush()
            copies = {}
            for target in targets:
                if target.id in writer.failed:
                    copies[target.id] = "failed"
                    continue
                try:
                    self.storage.publish(target, storage_id, writer.chunks)
                    copies[target.id] = "verified"
                except Exception:
                    copies[target.id] = "failed"
            if not any(v == "verified" for v in copies.values()):
                raise DomainError(
                    "unavailable", "No verified backup copy was published"
                )
            if logical or logical_kv:
                connection, _ = connection_for(resources[0])
            else:
                connection, credential = self.provisioner._administration(cluster)
            catalog = [
                {"name": r.name, "kind": r.kind} for r in self._catalog(cluster.id)
            ]
            manifest = {
                "storageId": storage_id,
                "chunks": writer.chunks,
                "sourceCredentialRef": connection.credentialRef,
                "catalog": ctx.service.store.encrypt({"resources": catalog}),
                "format": "logical-postgres-v1"
                if logical
                else "logical-kv-v1"
                if logical_kv
                else "s3-tar"
                if cluster.kind == "s3"
                else "physical-tar-gzip",
            }
            updated = artifact.model_copy(
                update={
                    "status": "ready"
                    if all(v == "verified" for v in copies.values())
                    else "degraded",
                    "copies": copies,
                    "manifest": manifest,
                    "verifiedAt": now(),
                    "updatedAt": now(),
                    "revision": artifact.revision + 1,
                }
            )
            with ctx.transaction() as records:
                records.save("backups", updated)
            if cluster.kind != "s3" and not logical and not logical_kv:
                try:
                    self.provisioner.agents.call(
                        source,
                        "remove-snapshot",
                        {"snapshotId": artifact.id},
                        ctx,
                        "remove-snapshot",
                    )
                except Exception:
                    pass
            self.retention(cluster.id, policy, targets, ctx)
        except Exception:
            with ctx.transaction() as records:
                current = records.one("backups", artifact.id)
                protected = current.status in ("ready", "degraded")
                if not protected:
                    records.save(
                        "backups",
                        current.model_copy(
                            update={"status": "failed", "updatedAt": now()}
                        ),
                    )
            if not protected:
                for target in targets:
                    try:
                        self.storage.remove(target, storage_id)
                    except Exception:
                        pass
            raise

    def _s3_archive(self, cluster, writer, ctx):
        index = 0
        with tarfile.open(fileobj=writer, mode="w|") as archive:
            for resource in self._catalog(cluster.id):
                if not resource.readConnectionId:
                    raise DomainError(
                        "conflict",
                        "S3 backup requires a read connection for every bucket",
                    )
                with ctx.transaction() as records:
                    connection = records.catalog.one(
                        "connections", resource.readConnectionId
                    )
                client = self.s3.client(
                    connection, self.provisioner.secret(connection.credentialRef)
                )
                try:
                    paginator = client.get_paginator("list_objects_v2")
                    for page in paginator.paginate(Bucket=resource.name):
                        for item in page.get("Contents", []):
                            ctx.check()
                            data = client.get_object(
                                Bucket=resource.name,
                                Key=item["Key"],
                                IfMatch=item["ETag"],
                            )
                            info = tarfile.TarInfo(str(index) + ".bin")
                            index += 1
                            info.size = data["ContentLength"]
                            info.pax_headers = {
                                "platform.bucket": resource.name,
                                "platform.key": item["Key"],
                                "platform.contentType": data.get(
                                    "ContentType", "application/octet-stream"
                                ),
                                "platform.metadata": json.dumps(
                                    data.get("Metadata", {})
                                ),
                            }
                            try:
                                archive.addfile(info, data["Body"])
                            finally:
                                data["Body"].close()
                finally:
                    client.close()

    def retention(self, cluster_id, policy, targets, ctx):
        from platform_backend.infrastructure.delivery.suspension_data import (
            backup_pinned,
        )

        with ctx.transaction() as records:
            backups = sorted(
                [
                    b
                    for b in records.all("backups")
                    if b.clusterId == cluster_id and b.status in ("ready", "degraded")
                ],
                key=lambda b: b.verifiedAt or b.createdAt,
                reverse=True,
            )
        for target in targets:
            verified = [b for b in backups if b.copies.get(target.id) == "verified"]
            pending = [b for b in backups if b.copies.get(target.id) == "expiring"]
            for backup in [*pending, *verified[policy.keepLast :]]:
                ctx.check()
                with ctx.transaction() as records:
                    current = records.one("backups", backup.id)
                    if backup_pinned(records.connection, backup.id):
                        continue
                    records.save(
                        "backups",
                        current.model_copy(
                            update={
                                "copies": {**current.copies, target.id: "expiring"},
                                "updatedAt": now(),
                            }
                        ),
                    )
                try:
                    with ctx.transaction() as records:
                        if backup_pinned(records.connection, backup.id):
                            current = records.one("backups", backup.id)
                            records.save(
                                "backups",
                                current.model_copy(
                                    update={
                                        "copies": {
                                            **current.copies,
                                            target.id: "verified",
                                        },
                                        "updatedAt": now(),
                                    }
                                ),
                            )
                            continue
                        self.storage.remove(target, backup.manifest["storageId"])
                except Exception:
                    continue
                with ctx.transaction() as records:
                    current = records.one("backups", backup.id)
                    copies = {**current.copies, target.id: "expired"}
                    status = (
                        current.status
                        if any(v == "verified" for v in copies.values())
                        else "expired"
                    )
                    records.save(
                        "backups",
                        current.model_copy(
                            update={
                                "copies": copies,
                                "status": status,
                                "updatedAt": now(),
                            }
                        ),
                    )

    def decrypted(self, artifact, target):
        key = AESGCM(
            base64.b64decode(self.provisioner.secret(artifact.keyRef), validate=True)
        )
        for entry in artifact.manifest["chunks"]:
            encrypted = self.storage.read(
                target, artifact.manifest["storageId"], entry["index"]
            )
            if (
                len(encrypted) != entry["size"]
                or hashlib.sha256(encrypted).hexdigest() != entry["sha256"]
            ):
                raise DomainError(
                    "unavailable", "Backup copy failed checksum verification"
                )
            yield key.decrypt(
                encrypted[:12],
                encrypted[12:],
                f"{artifact.id}:{entry['index']}".encode(),
            )

    def decrypted_available(self, artifact, targets):
        cipher = AESGCM(
            base64.b64decode(self.provisioner.secret(artifact.keyRef), validate=True)
        )
        failed = set()
        for entry in artifact.manifest["chunks"]:
            for target in targets:
                if target.id in failed:
                    continue
                try:
                    data = self.storage.read(
                        target, artifact.manifest["storageId"], entry["index"]
                    )
                    if (
                        len(data) != entry["size"]
                        or hashlib.sha256(data).hexdigest() != entry["sha256"]
                    ):
                        raise ValueError("Checksum mismatch")
                    plain = cipher.decrypt(
                        data[:12], data[12:], f"{artifact.id}:{entry['index']}".encode()
                    )
                    yield plain
                    break
                except Exception:
                    failed.add(target.id)
            else:
                raise DomainError(
                    "unavailable", "No readable verified backup copy remains"
                )

    def start_from_suspension(self, ctx):
        """Replay the paused environment's archive into its exclusive cluster."""
        from sqlalchemy import select
        from platform_backend.modules.delivery.repository import environments

        request = ctx.request["suspensionRestore"]
        replayed = ctx.request.get("suspensionRestoreApplied") == request["backupId"]
        with ctx.transaction() as records:
            cluster = records.catalog.one("clusters", ctx.job["clusterId"])
            raw = records.connection.scalar(
                select(environments.c.payload).where(
                    environments.c.id == request["environmentId"]
                )
            )
            state = json.loads(raw) if raw else {}
            snapshot = state.get("suspended") or {}
            entry = next(
                (
                    entry
                    for entry in snapshot.get("data", {}).get("clusters", [])
                    if entry["id"] == cluster.id
                    and entry["stop"]
                    and entry.get("restoreBackup")
                ),
                None,
            )
            if (
                cluster.management != "managed"
                or cluster.kind not in {"s3", "kv"}
                or (
                    cluster.phase != "stopped"
                    and not (cluster.phase == "ready" and replayed)
                )
                or not entry
                or state.get("operationId") != request["operationId"]
                or snapshot.get("id") != request["suspensionId"]
                or snapshot.get("phase") != "resuming"
                or snapshot.get("dataBackups", {}).get(cluster.id)
                != request["backupId"]
            ):
                raise DomainError("conflict", "Suspension no longer owns this restore")
            artifact = records.one("backups", request["backupId"])
            expected_format = "s3-tar" if cluster.kind == "s3" else "logical-kv-v1"
            if (
                artifact.clusterId != cluster.id
                or artifact.sourceJobId
                != snapshot["dataJobs"].get("backup/" + cluster.id)
                or artifact.status not in {"ready", "degraded"}
                or not artifact.verifiedAt
                or artifact.manifest.get("format") != expected_format
            ):
                raise DomainError(
                    "conflict", "The saved backup does not match the suspension"
                )
            targets = [
                records.one("targets", identity)
                for identity in entry["backupTargetIds"]
                if artifact.copies.get(identity) == "verified"
            ]
            targets = [target for target in targets if target.status == "active"]
            if not targets:
                raise DomainError("conflict", "No verified suspension backup remains")
            live = {
                resource.name: resource
                for resource in records.catalog.all("resources")
                if resource.clusterId == cluster.id and resource.status != "archived"
            }
            saved = ctx.service.store.decrypt(artifact.manifest["catalog"])["resources"]
            if {r["name"]: r["kind"] for r in saved} != {
                name: resource.kind for name, resource in live.items()
            } or (
                cluster.kind == "s3"
                and any(not r.writeConnectionId for r in live.values())
            ):
                raise DomainError("conflict", "Data resources changed since suspension")
            resources = {name: resource.id for name, resource in live.items()}
            if cluster.phase == "ready" and replayed:
                return

        def replay():
            if replayed:
                return
            if cluster.kind == "s3":
                self._restore_s3(ctx, artifact, targets, resources)
            else:

                def destination(namespace):
                    if namespace not in resources:
                        raise DomainError(
                            "conflict", "Backup references an unknown namespace"
                        )
                    return self.provisioner._administration(cluster)

                self.logical_kv.restore_archive(
                    IteratorReader(self.decrypted_available(artifact, targets)),
                    destination,
                    ctx,
                )
            with ctx.transaction() as records:
                current = records.one("backups", artifact.id)
                records.save(
                    "backups", current.model_copy(update={"lastRestoreAt": now()})
                )
            ctx.request["suspensionRestoreApplied"] = artifact.id
            ctx.save()

        # Keep the catalog stopped and the application offline until replay
        # succeeds. Existing volumes are retained throughout recovery.
        self.provisioner.start(ctx, before_ready=replay)

    def restore(self, ctx):
        with ctx.transaction() as records:
            plan = records.one("plans", ctx.request["planId"])
            artifact = records.one("backups", plan.restoreBackupId)
            targets = [
                records.one("targets", id)
                for id, status in artifact.copies.items()
                if status == "verified"
            ]
        if not targets:
            raise DomainError("conflict", "No verified copy can be restored")
        cluster, nodes = self.provisioner.context(ctx)
        logical = artifact.manifest["format"] == "logical-postgres-v1"
        logical_kv = artifact.manifest["format"] == "logical-kv-v1"
        if cluster.kind != "s3" and not logical and not logical_kv:
            node = nodes[0]
            target = SimpleNamespace(vpsId=node.vpsId, directory="restore")
            snapshot = "restore-" + ctx.job["id"]
            chunks = []
            for i, block in enumerate(self.decrypted_available(artifact, targets)):
                ctx.check()
                self.provisioner.agents.upload(target, snapshot, i, block, restore=True)
                chunks.append(
                    {
                        "index": i,
                        "size": len(block),
                        "sha256": hashlib.sha256(block).hexdigest(),
                    }
                )
            self.provisioner.agents.publish(target, snapshot, chunks, restore=True)
            self.provisioner.agents.call(
                node, "restore", {"snapshotId": snapshot}, ctx, "restore-files"
            )
            ctx.request["physicalRestore"] = True
            ctx.save()
        ctx.request["isRestore"] = True
        ctx.save()
        self.provisioner.apply(ctx)
        # Recreate catalog and independent credentials; do not inherit project access.
        source = ctx.service.store.decrypt(artifact.manifest["catalog"])["resources"]
        resource_ids = ctx.request.setdefault("restoredResources", {})
        for entry in source:
            if entry["name"] not in resource_ids:
                timestamp = now()
                model = Resource(
                    id=ident("dr"),
                    revision=1,
                    createdAt=timestamp,
                    updatedAt=timestamp,
                    clusterId=cluster.id,
                    kind=entry["kind"],
                    name=entry["name"],
                    bindings=cluster.bindings,
                )
                with ctx.transaction() as records:
                    records.catalog.save("resources", model, new=True)
                resource_ids[entry["name"]] = model.id
                ctx.save()
            ctx.request["resourceId"] = resource_ids[entry["name"]]
            ctx.save()
            self.provisioner.provision_resource(ctx)
        if logical:

            def destination(name):
                if name not in resource_ids:
                    raise DomainError(
                        "unavailable", "Logical stream references an unknown database"
                    )
                with ctx.transaction() as records:
                    resource = records.catalog.one("resources", resource_ids[name])
                    current = records.catalog.one("clusters", cluster.id)
                connection, credential = self.provisioner._administration(current)
                return resource, connection, credential

            self.logical.restore_archive(
                IteratorReader(self.decrypted_available(artifact, targets)),
                destination,
                ctx,
            )
        if logical_kv:

            def destination_kv(namespace):
                if namespace not in resource_ids:
                    raise DomainError(
                        "unavailable", "KV stream references an unknown namespace"
                    )
                with ctx.transaction() as records:
                    current = records.catalog.one("clusters", cluster.id)
                return self.provisioner._administration(current)

            self.logical_kv.restore_archive(
                IteratorReader(self.decrypted_available(artifact, targets)),
                destination_kv,
                ctx,
            )
        if cluster.kind == "s3":
            self._restore_s3(ctx, artifact, targets, resource_ids)
        with ctx.transaction() as records:
            current = records.catalog.one("clusters", cluster.id)
            records.catalog.save(
                "clusters",
                current.model_copy(update={"phase": "ready", "updatedAt": now()}),
            )
            current_backup = records.one("backups", artifact.id)
            records.save(
                "backups", current_backup.model_copy(update={"lastRestoreAt": now()})
            )

        if cluster.kind != "s3" and not logical and not logical_kv:
            try:
                self.provisioner.agents.call(
                    nodes[0],
                    "remove-snapshot",
                    {"snapshotId": snapshot},
                    ctx,
                    "restore-cleanup",
                )
            except Exception:
                pass

    def _restore_s3(self, ctx, artifact, targets, resources):
        from boto3.s3.transfer import TransferConfig

        reader = IteratorReader(self.decrypted_available(artifact, targets))
        clients = {}
        try:
            with tarfile.open(fileobj=reader, mode="r|") as archive:
                for member in archive:
                    ctx.check()
                    if not member.isfile():
                        continue
                    bucket = member.pax_headers["platform.bucket"]
                    key = member.pax_headers["platform.key"]
                    if bucket not in resources:
                        raise DomainError(
                            "unavailable", "Backup object references an unknown bucket"
                        )
                    if bucket not in clients:
                        with ctx.transaction() as records:
                            resource = records.catalog.one(
                                "resources", resources[bucket]
                            )
                            connection = records.catalog.one(
                                "connections", resource.writeConnectionId
                            )
                        clients[bucket] = self.s3.client(
                            connection,
                            self.provisioner.secret(connection.credentialRef),
                        )
                    body = archive.extractfile(member)
                    try:

                        class ForwardReader:
                            def read(self, size=-1):
                                return body.read(size)

                        clients[bucket].upload_fileobj(
                            ForwardReader(),
                            bucket,
                            key,
                            ExtraArgs={
                                "ContentType": member.pax_headers.get(
                                    "platform.contentType", "application/octet-stream"
                                ),
                                "Metadata": json.loads(
                                    member.pax_headers.get("platform.metadata", "{}")
                                ),
                            },
                            Config=TransferConfig(
                                use_threads=False,
                                max_concurrency=1,
                                multipart_chunksize=8388608,
                            ),
                        )
                    finally:
                        body.close()
        finally:
            for client in clients.values():
                client.close()

    def copy(self, ctx):
        with ctx.transaction() as records:
            artifact = records.one("backups", ctx.request["backupId"])
            target = records.one("targets", ctx.request["targetId"])
            if target.status != "active":
                raise DomainError("conflict", "Backup destination is archived")
            source = next(
                (
                    records.one("targets", id)
                    for id, status in artifact.copies.items()
                    if status == "verified"
                ),
                None,
            )
            if source is None:
                raise DomainError("conflict", "No verified source backup copy")
        if artifact.copies.get(target.id) == "verified":
            return
        for chunk in artifact.manifest["chunks"]:
            ctx.check()
            data = self.storage.read(
                source, artifact.manifest["storageId"], chunk["index"]
            )
            if hashlib.sha256(data).hexdigest() != chunk["sha256"]:
                raise DomainError("unavailable", "Source backup copy is corrupted")
            self.storage.upload(
                target, artifact.manifest["storageId"], chunk["index"], data
            )
        self.storage.publish(
            target, artifact.manifest["storageId"], artifact.manifest["chunks"]
        )
        with ctx.transaction() as records:
            current = records.one("backups", artifact.id)
            records.save(
                "backups",
                current.model_copy(
                    update={
                        "copies": {**current.copies, target.id: "verified"},
                        "updatedAt": now(),
                    }
                ),
            )

    def delete_copy(self, ctx):
        from platform_backend.infrastructure.delivery.suspension_data import (
            backup_pinned,
        )

        with ctx.transaction() as records:
            artifact = records.one("backups", ctx.request["backupId"])
            target = records.one("targets", ctx.request["targetId"])
            if backup_pinned(records.connection, artifact.id):
                raise DomainError(
                    "conflict", "Backup is retained by a suspended application"
                )
            verified = [
                id for id, status in artifact.copies.items() if status == "verified"
            ]
            if target.id not in verified:
                return
            if len(verified) == 1 and not ctx.request.get("allowLast"):
                raise DomainError(
                    "conflict",
                    "Explicit confirmation is required to delete the last verified copy",
                )
        with ctx.transaction() as records:
            if backup_pinned(records.connection, artifact.id):
                raise DomainError(
                    "conflict", "Backup is retained by a suspended application"
                )
            self.storage.remove(target, artifact.manifest["storageId"])
            current = records.one("backups", artifact.id)
            copies = {**current.copies, target.id: "expired"}
            records.save(
                "backups",
                current.model_copy(
                    update={
                        "copies": copies,
                        "status": "degraded"
                        if any(v == "verified" for v in copies.values())
                        else "expired",
                        "updatedAt": now(),
                    }
                ),
            )
