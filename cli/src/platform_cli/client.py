"""Account-authenticated Platform HTTP, including private opaque enrollment files."""

import json
import hashlib
import hmac
import re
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

    def prepare_grafana(self):
        """Run the normal authenticated launch preparation without following redirects or moving cookies."""
        base = validate_url(self.state.get("url", ""))
        if not self.state.get("session"):
            raise ClientError("Run platform login first")
        response = self.http.get(base + "/api/v1/grafana/oauth/launch", headers={
            "Cookie": "platform_session=" + self.state["session"], "Accept": "text/html",
        })
        if response.status_code != 303:
            raise APIError(response.status_code, "Grafana launch preparation did not complete")
        return {"prepared": True, "browserSignInRequiredForUi": True}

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

    def download_enrollment(self,path,output):
        return self.download_private_artifact(path,output)

    def download_control_installer(self,path,output,revision):
        if type(revision) is not int or revision<1:raise ClientError("Positive control delivery revision required")
        return self.download_private_artifact(path,output,revision_header="X-Control-Delivery-Revision",
            revision_field="revision",expected_revision=revision,max_bytes=65536)

    def download_private_artifact(self,path,output,*,revision_header="X-Configuration-Generation",
        revision_field="generation",expected_revision=None,max_bytes=16*1024*1024):
        base=self.state.get("apiUrl")
        if not base or not self.state.get("deviceId"):raise ClientError("Run platform vpn connect first")
        output=Path(output)
        output.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        info=output.parent.stat()
        if output.parent.is_symlink() or info.st_uid!=os.getuid() or info.st_mode&0o077:
            raise ClientError("Enrollment output requires a private directory owned by you")
        if output.exists() or output.is_symlink():raise ClientError("Refusing to overwrite an enrollment artifact")
        headers={"Accept":"application/octet-stream","Cache-Control":"no-cache",
            "X-Platform-Device-Id":self.state["deviceId"]}
        if self.state.get("session"):
            headers["Cookie"]="platform_session="+self.state["session"]
            headers["X-CSRF-Token"]=self.state["csrf"]
        temporary=None
        try:
            with self.http.stream("GET",base+"/api/v1"+path,headers=headers) as response:
                if response.status_code!=200:raise APIError(response.status_code,"Enrollment download rejected")
                expected=response.headers.get("X-Artifact-SHA256","")
                generation=response.headers.get(revision_header,"")
                if (response.headers.get("Content-Type","").split(";",1)[0]!="application/octet-stream"
                        or not re.fullmatch(r"[a-f0-9]{64}",expected) or not re.fullmatch(r"[1-9][0-9]{0,18}",generation)):
                    raise ClientError("Invalid enrollment download metadata")
                if expected_revision is not None and int(generation)!=expected_revision:
                    raise ClientError("Control installer revision mismatch")
                fd,temporary=tempfile.mkstemp(dir=output.parent,prefix=".enrollment-")
                digest=hashlib.sha256();size=0
                with os.fdopen(fd,"wb") as stream:
                    for chunk in response.iter_bytes():
                        size+=len(chunk)
                        if size>max_bytes:raise ClientError("Enrollment artifact exceeds download limit")
                        stream.write(chunk);digest.update(chunk)
                    stream.flush();os.fsync(stream.fileno())
                if not hmac.compare_digest(digest.hexdigest(),expected):raise ClientError("Enrollment checksum mismatch")
                # Publish only a verified file, never replace an existing path.
                os.link(temporary,output)
                directory=os.open(output.parent,os.O_DIRECTORY)
                try:os.fsync(directory)
                finally:os.close(directory)
                return {"path":str(output),"sha256":expected,revision_field:int(generation)}
        finally:
            if temporary and os.path.exists(temporary):os.unlink(temporary)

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
