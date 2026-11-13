"""GitHub source and private S3 object storage adapters."""

import base64
import json
import posixpath
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from botocore.exceptions import BotoCoreError, ClientError
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.s3 import S3Browser
from platform_backend.infrastructure.github import GitHubProvider
from platform_backend.modules.documentation.models import ASSET_TYPES, relative_path


class DocumentationGitHub(GitHubProvider):
    def repository_id(self, repository):
        value = self._get(self._base(repository)).get("id")
        if not isinstance(value, int) or value <= 0:
            raise DomainError(
                "upstream_unavailable", "Invalid GitHub repository identity"
            )
        return str(value)

    def directory(self, repository, commit, root):
        relative_path(root)
        base = self._base(repository)
        tree = self._get(base + "/git/trees/" + commit + "?recursive=1")
        if tree.get("truncated"):
            raise DomainError("invalid_input", "Repository tree is incomplete")
        selected = []
        prefix = root + "/"
        for entry in tree["tree"]:
            if not entry["path"].startswith(prefix):
                continue
            path = entry["path"][len(prefix) :]
            if not (
                path.endswith((".md", ".markdown", ".yaml", ".yml"))
                or posixpath.splitext(path)[1].lower() in ASSET_TYPES
            ):
                continue
            if entry["type"] != "blob" or entry["mode"] not in ("100644", "100755"):
                raise DomainError(
                    "invalid_input", "Documentation files must be regular files"
                )
            if entry.get("size", 0) > 2 * 1024 * 1024:
                raise DomainError("invalid_input", "Documentation file exceeds 2 MiB")
            selected.append((path, entry))
        if len(selected) > 500:
            raise DomainError("invalid_input", "Too many documentation files")
        files, total, deadline = {}, 0, time.monotonic() + 300
        for path, entry in selected:
            if time.monotonic() > deadline:
                raise DomainError("unavailable", "Documentation fetch timed out")
            value = self._get(base + "/git/blobs/" + entry["sha"])
            if value.get("encoding") != "base64":
                raise DomainError("upstream_unavailable", "Invalid GitHub blob")
            content = base64.b64decode(value["content"], validate=False)
            total += len(content)
            if len(content) > 2 * 1024 * 1024 or total > 12 * 1024 * 1024:
                raise DomainError("invalid_input", "Documentation exceeds size limit")
            files[path] = content
        return files


class DocumentationS3:
    def __init__(self, settings):
        self.settings = settings

    def client(self):
        s = self.settings
        if (
            not s.documentation_s3_endpoint
            or not s.documentation_s3_bucket
            or not s.documentation_s3_credentials_file
        ):
            raise DomainError(
                "unavailable", "Documentation S3 storage is not configured"
            )
        endpoint = urlsplit(s.documentation_s3_endpoint)
        if (
            endpoint.scheme not in ("http", "https")
            or not endpoint.hostname
            or endpoint.username
            or endpoint.password
            or endpoint.path not in ("", "/")
            or endpoint.query
            or endpoint.fragment
        ):
            raise DomainError("unavailable", "Invalid documentation S3 endpoint")
        try:
            credential = Path(s.documentation_s3_credentials_file).read_text()
            value = json.loads(credential)
            if not value.get("accessKeyId") or not value.get("secretAccessKey"):
                raise ValueError()
        except (OSError, ValueError):
            raise DomainError("unavailable", "Cannot read documentation S3 credentials")
        connection = SimpleNamespace(
            host=endpoint.hostname,
            port=endpoint.port or (443 if endpoint.scheme == "https" else 80),
            fallbackHosts=[],
            region=s.documentation_s3_region,
            tlsMode="verify-full" if endpoint.scheme == "https" else "disable",
        )
        return S3Browser(s.data_allowed_networks).client(connection, credential)

    def put(self, key, content, content_type):
        client = self.client()
        try:
            client.put_object(
                Bucket=self.settings.documentation_s3_bucket,
                Key=key,
                Body=content,
                ContentType=content_type,
                CacheControl="private, no-store",
            )
        except (BotoCoreError, ClientError, OSError, ValueError):
            raise DomainError(
                "unavailable", "Cannot write documentation to S3"
            ) from None
        finally:
            client.close()

    def get(self, key):
        client = self.client()
        body = None
        try:
            result = client.get_object(
                Bucket=self.settings.documentation_s3_bucket, Key=key
            )
            body = result["Body"]
            value = body.read(2 * 1024 * 1024 + 1)
            if len(value) > 2 * 1024 * 1024:
                raise ValueError()
            return value
        except (BotoCoreError, ClientError, OSError, ValueError):
            raise DomainError(
                "unavailable", "Cannot read documentation from S3"
            ) from None
        finally:
            if body:
                body.close()
            client.close()
