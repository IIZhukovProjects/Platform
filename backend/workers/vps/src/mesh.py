"""Small deterministic WireGuard / private DNS configuration renderers."""

from __future__ import annotations

import base64
import ipaddress
import re

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)


def keypair():
    key = X25519PrivateKey.generate()
    return (
        base64.b64encode(
            key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        ).decode(),
        base64.b64encode(
            key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        ).decode(),
    )


def safe_key(value):
    try:
        if len(base64.b64decode(value, validate=True)) != 32:
            raise ValueError()
    except Exception as exc:
        raise ValueError("Invalid WireGuard key") from exc
    return value


def wg_config(private_key, address, peers, listen_port=51820, forwarding_cidr=None):
    ipaddress.ip_interface(address)
    lines = [
        "[Interface]",
        f"""PrivateKey = {safe_key(private_key)}""",
        f"""Address = {address}""",
        f"""ListenPort = {int(listen_port)}""",
    ]
    if forwarding_cidr:
        ipaddress.ip_network(forwarding_cidr)
        lines += [
            "PostUp = /usr/local/lib/platform-mesh-forward up",
            "PostDown = /usr/local/lib/platform-mesh-forward down",
        ]
    for peer in peers:
        lines += ["", "[Peer]", f"""PublicKey = {safe_key(peer["public_key"])}"""]
        allowed = peer["allowed_ips"]
        for cidr in allowed:
            network = ipaddress.ip_network(cidr, strict=False)
            if network.prefixlen == 0:
                raise ValueError("Default routes are forbidden")
        lines += ["AllowedIPs = " + ", ".join(allowed)]
        if peer.get("endpoint"):
            endpoint = peer["endpoint"]
            if not re.fullmatch("[A-Za-z0-9.\\-:\\[\\]]+:\\d+", endpoint):
                raise ValueError("Invalid endpoint")
            lines += [f"""Endpoint = {endpoint}""", "PersistentKeepalive = 25"]
    return "\n".join(lines) + "\n"


def dns_config(address, domain, records):
    ipaddress.ip_address(address)
    if not re.fullmatch("[a-z0-9.-]+", domain):
        raise ValueError("Invalid DNS domain")
    lines = [
        "port=53",
        f"""listen-address={address}""",
        "bind-interfaces",
        "no-resolv",
        "no-hosts",
        "server=1.1.1.1",
        "server=1.0.0.1",
        f"""local=/{domain}/""",
    ]
    for name, ip in sorted(records.items()):
        if not re.fullmatch("[a-z0-9.-]+", name):
            raise ValueError("Invalid DNS record")
        ipaddress.ip_address(ip)
        lines.append(f"""host-record={name},{ip}""")
    return "\n".join(lines) + "\n"


def forwarding_script(cidr):
    """Permit only managed VPN peer forwarding; retain Docker/default firewall policy."""
    network = ipaddress.ip_network(cidr)
    if network.version != 4 or network.prefixlen < 16:
        raise ValueError("Mesh forwarding requires a bounded private IPv4 network")
    if not network.is_private:
        raise ValueError("Mesh network must be private")
    subnet = str(network)
    return f"""#!/bin/sh\nset -eu\n# Only this precise platform rule is added/removed. Never flush any chain.\nfor chain in DOCKER-USER FORWARD; do\n    if ! iptables -w -n -L "$chain" >/dev/null 2>&1; then continue; fi\n    if [ "${{1:-up}}" = down ]; then\n        while iptables -w -C "$chain" -i wg-platform -o wg-platform -s {subnet} -d {subnet} -j ACCEPT 2>/dev/null; do\n            iptables -w -D "$chain" -i wg-platform -o wg-platform -s {subnet} -d {subnet} -j ACCEPT\n        done\n    else\n        if ! iptables -w -C "$chain" -i wg-platform -o wg-platform -s {subnet} -d {subnet} -j ACCEPT 2>/dev/null; then\n            iptables -w -I "$chain" 1 -i wg-platform -o wg-platform -s {subnet} -d {subnet} -j ACCEPT\n        fi\n    fi\ndone\n"""
