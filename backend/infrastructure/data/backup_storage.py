"""Backup destinations share opaque, immutable encrypted chunks and a commit manifest."""

import hashlib
import json
import re
from contextlib import contextmanager

from botocore.exceptions import ClientError
from platform_backend.common.errors import DomainError

from .s3 import S3Browser

MAX_CHUNK = 4 * 1024 * 1024 + 64


class BackupDestinations:
    def __init__(self, provisioner, networks):
        self.backends = {
            "vps": provisioner.agents,
            "s3": S3BackupStorage(provisioner, networks),
        }

    def upload(self, target, backup, index, data):
        return self.backends[target.kind].upload(target, backup, index, data)

    def publish(self, target, backup, chunks):
        return self.backends[target.kind].publish(target, backup, chunks)

    def read(self, target, backup, index):
        return self.backends[target.kind].read(target, backup, index)

    def remove(self, target, backup):
        return self.backends[target.kind].remove(target, backup)


class S3BackupStorage:
    def __init__(self, provisioner, networks):
        self.provisioner = provisioner
        self.browser = S3Browser(networks)

    @contextmanager
    def client(self, target):
        with self.provisioner.repository.transaction() as records:
            resource = records.catalog.one("resources", target.resourceId)
            cluster = records.catalog.one("clusters", resource.clusterId)
            if (
                resource.status == "archived"
                or cluster.phase not in ("ready", "degraded", "registered")
                or not resource.writeConnectionId
            ):
                raise DomainError("unavailable", "Backup S3 resource is unavailable")
            connection = records.catalog.one("connections", resource.writeConnectionId)
            if (
                resource.kind != "s3-bucket"
                or connection.clusterId != resource.clusterId
                or connection.purpose != "browsing-write"
            ):
                raise DomainError(
                    "invalid_input",
                    "Backup destination requires a bucket write connection",
                )
        client = self.browser.client(
            connection, self.provisioner.secret(connection.credentialRef)
        )
        try:
            yield client, resource.name
        finally:
            client.close()

    def key(self, target, backup, index=None):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,90}", backup):
            raise DomainError("invalid_input", "Invalid backup identity")
        prefix = f"{target.prefix}/{target.id}/{backup}/"
        if index is None:
            return prefix
        if index == "manifest.json":
            return prefix + index
        if not isinstance(index, int) or not 0 <= index < 1000000:
            raise DomainError("invalid_input", "Invalid backup chunk index")
        return prefix + str(index)

    def _get(self, client, bucket, key, maximum):
        try:
            response = client.get_object(Bucket=bucket, Key=key)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("NoSuchKey", "NotFound", "404"):
                return None
            raise
        try:
            value = response["Body"].read(maximum + 1)
            if len(value) > maximum:
                raise DomainError("unavailable", "Backup object exceeds size limit")
            return value
        finally:
            response["Body"].close()

    def _put_once(self, client, bucket, key, value):
        try:
            client.put_object(
                Bucket=bucket,
                Key=key,
                Body=value,
                ContentType="application/octet-stream",
                IfNoneMatch="*",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in (
                "PreconditionFailed",
                "ConditionalRequestConflict",
                "412",
                "409",
            ):
                raise
        existing = self._get(client, bucket, key, len(value))
        if existing != value:
            raise DomainError("conflict", "Published backup objects are immutable")

    def upload(self, target, backup, index, data):
        if len(data) > MAX_CHUNK:
            raise DomainError("invalid_input", "Backup chunk exceeds size limit")
        key = self.key(target, backup, index)
        with self.client(target) as (client, bucket):
            manifest = self._get(
                client,
                bucket,
                self.key(target, backup, "manifest.json"),
                128 * 1024 * 1024,
            )
            if manifest is not None:
                if self._get(client, bucket, key, MAX_CHUNK) == data:
                    return
                raise DomainError("conflict", "Published backups are immutable")
            self._put_once(client, bucket, key, data)

    def publish(self, target, backup, chunks):
        if not chunks or len(chunks) > 1000000:
            raise DomainError("invalid_input", "Invalid backup manifest")
        with self.client(target) as (client, bucket):
            for i, chunk in enumerate(chunks):
                if chunk["index"] != i or not 0 < chunk["size"] <= MAX_CHUNK:
                    raise DomainError("invalid_input", "Invalid backup chunk metadata")
                data = self._get(client, bucket, self.key(target, backup, i), MAX_CHUNK)
                if (
                    data is None
                    or len(data) != chunk["size"]
                    or hashlib.sha256(data).hexdigest() != chunk["sha256"]
                ):
                    raise DomainError(
                        "unavailable", "S3 backup checksum verification failed"
                    )
            value = json.dumps(
                {"chunks": chunks}, sort_keys=True, separators=(",", ":")
            ).encode()
            self._put_once(
                client, bucket, self.key(target, backup, "manifest.json"), value
            )

    def read(self, target, backup, index):
        with self.client(target) as (client, bucket):
            value = self._get(
                client, bucket, self.key(target, backup, index), MAX_CHUNK
            )
            if value is None:
                raise DomainError("unavailable", "Backup chunk is missing")
            return value

    def remove(self, target, backup):
        with self.client(target) as (client, bucket):
            prefix = self.key(target, backup)
            # Repeat the first page: deleting objects invalidates some provider cursors.
            while True:
                page = client.list_objects_v2(
                    Bucket=bucket, Prefix=prefix, MaxKeys=1000
                )
                keys = [{"Key": item["Key"]} for item in page.get("Contents", [])]
                if not keys:
                    return
                result = client.delete_objects(
                    Bucket=bucket, Delete={"Objects": keys, "Quiet": True}
                )
                if result.get("Errors"):
                    raise DomainError("unavailable", "Storage refused backup deletion")
