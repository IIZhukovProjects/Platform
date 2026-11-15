"""GitHub App read adapter. No credentials or HTTP types cross the provider boundary."""

import base64
from datetime import datetime
import json
from pathlib import Path, PurePosixPath
import re
import threading
import time
from urllib.parse import quote, urlsplit

import httpx
from platform_backend.infrastructure import traced_http
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from platform_backend.common.errors import DomainError
from platform_backend.modules.projects.models import Snapshot


def normalize_url(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() != "github.com"
        or parsed.query
        or parsed.fragment
    ):
        raise DomainError(
            "invalid_input", "Expected https://github.com/owner/repository"
        )
    parts = parsed.path.rstrip("/").removesuffix(".git").split("/")
    if (
        len(parts) != 3
        or parts[0]
        or any(
            not re.fullmatch(r"[A-Za-z0-9_.-]+", p) or p in (".", "..")
            for p in parts[1:]
        )
    ):
        raise DomainError("invalid_input", "Invalid GitHub repository URL")
    return "https://github.com/" + "/".join(parts[1:])


def _b64(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


class GitHubProvider:
    def __init__(self, settings, *, transport=None):
        self.settings = settings
        self.client = traced_http.Client(
            base_url="https://api.github.com",
            timeout=20,
            follow_redirects=False,
            transport=transport,
            trust_env=False,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2026-03-10",
            },
        )
        self.lock = threading.Lock()
        self.token = None
        self.expires = 0
        self.private_key = None

    def close(self):
        self.client.close()

    def _jwt(self):
        if (
            not self.settings.github_app_id
            or not self.settings.github_installation_id
            or not self.settings.github_private_key_file
        ):
            raise DomainError("unavailable", "GitHub App is not configured")
        if self.private_key is None:
            try:
                self.private_key = serialization.load_pem_private_key(
                    Path(self.settings.github_private_key_file).read_bytes(),
                    password=None,
                )
            except (OSError, ValueError, TypeError) as exc:
                raise DomainError(
                    "unavailable", "Cannot load GitHub App private key"
                ) from exc
        header = _b64(b'{"alg":"RS256","typ":"JWT"}')
        payload = _b64(
            json.dumps(
                {
                    "iat": int(time.time()) - 60,
                    "exp": int(time.time()) + 540,
                    "iss": self.settings.github_app_id,
                }
            ).encode()
        )
        message = f"{header}.{payload}".encode()
        signature = self.private_key.sign(message, padding.PKCS1v15(), hashes.SHA256())
        return message.decode() + "." + _b64(signature)

    def _request(self, method, path, token, body=None):
        try:
            with self.client.stream(
                method, path, headers={"Authorization": "Bearer " + token} if token else {}, json=body
            ) as response:
                if response.status_code >= 300:
                    # Upstream bodies and headers can include credentials; never propagate them.
                    raise DomainError(
                        "upstream_unavailable",
                        f"GitHub returned HTTP {response.status_code}; check installation access and rate limits",
                    )
                content = bytearray()
                for part in response.iter_bytes():
                    content.extend(part)
                    if len(content) > 16 * 1024 * 1024:
                        raise DomainError(
                            "invalid_input", "GitHub response exceeds size limit"
                        )
                return json.loads(content)
        except (httpx.HTTPError, ValueError) as exc:
            raise DomainError("upstream_unavailable", "GitHub request failed") from exc

    def _installation_token(self):
        with self.lock:
            if self.token is None or time.time() >= self.expires - 60:
                data = self._request(
                    "POST",
                    f"/app/installations/{self.settings.github_installation_id}/access_tokens",
                    self._jwt(),
                    {"permissions": {"contents": "read", "metadata": "read"}},
                )
                self.token = data["token"]
                self.expires = datetime.fromisoformat(
                    data["expires_at"].replace("Z", "+00:00")
                ).timestamp()
            return self.token

    def configured(self):
        return all((self.settings.github_app_id, self.settings.github_installation_id,
                    self.settings.github_private_key_file))

    def _get(self, path):
        return self._request("GET", path, self._installation_token() if self.configured() else None)

    def checkout_token(self, url):
        if not self.configured():
            return None
        # Use installation credentials only for a private repository.
        repository = self._get("/repos/" + normalize_url(url).removeprefix("https://github.com/"))
        return self._installation_token() if repository["private"] else None

    def _base(self, repository):
        return "/repos/" + normalize_url(repository.url).removeprefix(
            "https://github.com/"
        )

    def head(self, repository):
        base = self._base(repository)
        ref = repository.ref
        if ref is None:
            ref = self._get(base)["default_branch"]
        data = self._get(base + "/commits/" + quote(ref, safe=""))
        sha = data.get("sha", "")
        if not re.fullmatch(r"[a-f0-9]{40,64}", sha):
            raise DomainError("upstream_unavailable", "Invalid GitHub commit response")
        return sha

    def snapshot(self, repository, commit, filenames):
        base = self._base(repository)
        tree = self._get(base + "/git/trees/" + commit + "?recursive=1")
        if tree.get("truncated"):
            raise DomainError(
                "invalid_input",
                "Repository tree is too large; scan would be incomplete",
            )
        deadline = time.monotonic() + 300
        selected = []
        for entry in tree["tree"]:
            path = entry["path"]
            if PurePosixPath(path).name not in filenames:
                continue
            if entry["type"] != "blob" or entry["mode"] not in ("100644", "100755"):
                raise DomainError("invalid_input", "Manifest must be a regular file")
            if entry.get("size", 0) > 65536:
                raise DomainError("invalid_input", "Manifest exceeds 64 KiB")
            selected.append(entry)
        if len(selected) > 500:
            raise DomainError(
                "invalid_input", "Repository contains more than 500 manifests"
            )
        files, total = {}, 0
        for entry in selected:
            if time.monotonic() > deadline:
                raise DomainError(
                    "upstream_unavailable", "Repository scan exceeded five minutes"
                )
            data = self._get(base + "/git/blobs/" + entry["sha"])
            if data.get("encoding") != "base64":
                raise DomainError("upstream_unavailable", "Unsupported blob encoding")
            try:
                content = base64.b64decode(data["content"])
            except (ValueError, KeyError) as exc:
                raise DomainError("upstream_unavailable", "Invalid blob") from exc
            total += len(content)
            if len(content) > 65536 or total > 8 * 1024 * 1024:
                raise DomainError("invalid_input", "Manifest size limit exceeded")
            files[entry["path"]] = content
        return Snapshot(commit=commit, files=files)
