"""Local keys and wg-quick integration. The server never sees client private keys."""

import base64
import ipaddress
import re
import shutil
import subprocess

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from .client import ClientError, load, private_write


def keys(path):
    if path.exists():
        private = load(path)["privateKey"]
        key = X25519PrivateKey.from_private_bytes(
            base64.b64decode(private, validate=True)
        )
    else:
        key = X25519PrivateKey.generate()
        private = base64.b64encode(
            key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        ).decode()
        import json

        private_write(path, json.dumps({"privateKey": private}))
    return private, base64.b64encode(
        key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode()


def render(private, connection):
    address = str(ipaddress.IPv4Address(connection["device"]["address"]))
    gateway = str(ipaddress.IPv4Address(connection["gatewayAddress"]))
    if (
        not ipaddress.ip_address(gateway).is_private
        or connection["allowedIps"] != [gateway + "/32"]
        or connection["dns"] != gateway
        or connection["apiUrl"] != f"http://{gateway}:8000"
    ):
        raise ClientError("Unexpected VPN routes or API address")
    endpoint = connection["endpoint"]
    if not re.fullmatch(r"[a-zA-Z0-9.-]+:51821", endpoint):
        raise ClientError("Invalid VPN endpoint")
    for key in (private, connection["gatewayPublicKey"]):
        if len(base64.b64decode(key, validate=True)) != 32:
            raise ClientError("Invalid WireGuard key")
    return f"""[Interface]
PrivateKey = {private}
Address = {address}/32
DNS = {gateway}
MTU = 1280

[Peer]
PublicKey = {connection["gatewayPublicKey"]}
Endpoint = {endpoint}
AllowedIPs = {gateway}/32
PersistentKeepalive = 25
"""


def tunnel(action, path):
    command = shutil.which("wg-quick")
    if not command:
        raise ClientError("Install WireGuard tools (wg-quick) before connecting")
    # Configuration contains no server-supplied hooks; never invoke a shell.
    try:
        subprocess.run(["sudo", command, action, str(path)], check=True)
    except subprocess.CalledProcessError:
        raise ClientError(
            "WireGuard did not complete; inspect the local tunnel"
        ) from None
