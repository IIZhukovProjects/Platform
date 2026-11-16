"""Authenticated platform HTTP client. Never obtains a service/agent token."""

import json
import os
import stat
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx


class ClientError(Exception):
    pass


class APIError(ClientError):
    def __init__(self, status_code, message):
        super().__init__(f"HTTP {status_code}: {message}")
        self.status_code = status_code


def private_write(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise ClientError("Refusing symlink in credential storage")
    os.chmod(path.parent, 0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".platform-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(value)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ClientError("Run platform login first")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ClientError("Credential file must have permissions 0600")
    return json.loads(path.read_text())


def validate_url(url, insecure=False):
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ClientError(
            "Expected a platform origin, e.g. https://platform.example.com"
        )
    if (
        parsed.scheme != "https"
        and parsed.hostname not in ("localhost", "127.0.0.1", "::1")
        and not insecure
    ):
        raise ClientError(
            "Login requires HTTPS; use --allow-insecure-http only for a trusted test environment"
        )
    return url.rstrip("/")


class Client:
    def __init__(self, state=None, *, transport=None):
        self.state = state or {}
        self.http = httpx.Client(
            timeout=30, transport=transport, follow_redirects=False, trust_env=False
        )

    def close(self):
        self.http.close()

    def request(self, method, path, body=None, *, vpn=True, headers=None):
        base = self.state.get("apiUrl") if vpn else self.state.get("url")
        if not base:
            raise ClientError(
                "Run platform vpn connect first" if vpn else "Run platform login first"
            )
        h = {"Accept": "application/json", **(headers or {})}
        if self.state.get("session"):
            h["Cookie"] = "platform_session=" + self.state["session"]
            h["X-CSRF-Token"] = self.state["csrf"]
        if vpn:
            if not self.state.get("deviceId"):
                raise ClientError("Run platform vpn connect first")
            h["X-Platform-Device-Id"] = self.state["deviceId"]
        if method in ("POST", "DELETE", "PUT", "PATCH"):
            h.setdefault("Idempotency-Key", uuid4().hex)
        response = self.http.request(
            method, base + "/api/v1" + path, json=body, headers=h
        )
        if response.status_code >= 300:
            # Never echo response bodies: external proxies may include credentials.
            try:
                message = (
                    response.json().get("error", {}).get("message", "Request rejected")
                )
            except ValueError:
                message = "Request rejected"
            raise APIError(response.status_code, message)
        return response.json() if response.status_code != 204 else None

    def login(self, url, login, password, insecure=False):
        self.state = {"url": validate_url(url, insecure)}
        result = self.request(
            "POST", "/auth/login", {"login": login, "password": password}, vpn=False
        )
        token = self.http.cookies.get("platform_session")
        if not token:
            raise ClientError("Platform did not issue a session")
        self.state.update(
            session=token,
            csrf=result["session"]["csrfToken"],
            userId=result["user"]["id"],
        )
        return self.state
