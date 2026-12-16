"""Ephemeral Docker registry authorization; public CA trust is additive only."""

import base64
import json
import os
import re
import secrets
import ssl
import stat
from contextlib import contextmanager
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import TemporaryDirectory

CA_ROOT = Path("/etc/docker/certs.d")
_FS_ANCHOR = Path(
    "/"
)  # Fixed production root; tests substitute an isolated filesystem namespace.
IMAGE = re.compile(r"[A-Za-z0-9.:/_-]+@sha256:[a-f0-9]{64}")


def _trust_directory(server):
    if not CA_ROOT.is_absolute() or ".." in CA_ROOT.parts:
        raise ValueError("Unsafe registry trust path")
    components = CA_ROOT.relative_to(_FS_ANCHOR).parts
    parent = os.open(_FS_ANCHOR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in (*components, server):
            info = os.fstat(parent)
            if info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
                raise ValueError("Unsafe registry trust owner")
            try:
                os.mkdir(component, 0o755, dir_fd=parent)
            except FileExistsError:
                pass
            child = os.open(
                component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
            )
            os.close(parent)
            parent = child
        info = os.fstat(parent)
        if info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
            raise ValueError("Unsafe registry trust owner")
        return parent
    except BaseException:
        os.close(parent)
        raise


def _existing_ca(parent, data):
    try:
        fd = os.open(
            "ca.crt", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
        )
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid not in (0, os.geteuid())
            or info.st_mode & 0o022
            or info.st_size > 65536
            or stream.read(65537) != data
        ):
            raise ValueError("Registry CA differs from existing trust")
    return True


def _trust(server, pem):
    host, port = server.split(":")
    address = IPv4Address(host)
    if (
        str(address) != host
        or not address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_unspecified
        or address.is_multicast
        or not port.isdecimal()
        or not 1 <= int(port) <= 65535
        or port != str(int(port))
        or not isinstance(pem, str)
        or len(pem) > 65536
        or "PRIVATE KEY" in pem
    ):
        raise ValueError("Invalid registry trust")
    ssl.create_default_context(cadata=pem)
    data = pem.encode("ascii")
    parent = _trust_directory(server)
    try:
        if _existing_ca(parent, data):
            return
        temporary = ".platform-ca-" + secrets.token_hex(16)
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                os.fchmod(stream.fileno(), 0o644)
                os.fsync(stream.fileno())
            try:
                os.link(
                    temporary,
                    "ca.crt",
                    src_dir_fd=parent,
                    dst_dir_fd=parent,
                    follow_symlinks=False,
                )
            except FileExistsError:
                if not _existing_ca(parent, data):
                    raise ValueError("Registry trust changed during publication")
            os.fsync(parent)
        finally:
            os.unlink(temporary, dir_fd=parent)
            os.fsync(parent)
    finally:
        os.close(parent)


@contextmanager
def registry_session(root, images, credentials=None):
    with TemporaryDirectory(dir=root) as directory:
        if credentials is not None:
            try:
                server = credentials.get("server") or images[0].split("/", 1)[0]
                if (
                    not images
                    or not isinstance(server, str)
                    or not re.fullmatch(r"[A-Za-z0-9.:-]+", server)
                    or not all(
                        image.startswith(server + "/") and IMAGE.fullmatch(image)
                        for image in images
                    )
                    or set(credentials) - {"server", "username", "password", "caPem"}
                    or any(
                        not isinstance(credentials[key], str)
                        or not 1 <= len(credentials[key]) <= 4096
                        or any(c in credentials[key] for c in "\r\n\0")
                        for key in ("username", "password")
                    )
                    or ":" in credentials["username"]
                ):
                    raise ValueError("Invalid registry authorization")
                if "caPem" in credentials:
                    _trust(server, credentials["caPem"])
                value = base64.b64encode(
                    (credentials["username"] + ":" + credentials["password"]).encode()
                ).decode()
                path = Path(directory) / "config.json"
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as stream:
                    json.dump({"auths": {server: {"auth": value}}}, stream)
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                IndexError,
            ):
                raise ValueError(
                    "Invalid private registry authorization or trust"
                ) from None
        yield ["docker", "--config", directory], directory
