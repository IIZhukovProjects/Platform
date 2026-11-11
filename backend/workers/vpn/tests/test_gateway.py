"""Firewall, peer restriction and autonomous expiry without privileged commands."""

import time
from types import SimpleNamespace

from platform_backend.modules.network.models import Device
from platform_vpn_gateway.gateway import Gateway


def test_gateway_allows_only_api_dns_and_has_timed_fail_closed_acl():
    calls = []
    configs = []

    def run(args, **kwargs):
        calls.append(args)
        if args[:2] == ["wg", "syncconf"]:
            from pathlib import Path

            configs.append(Path(args[-1]).read_text())
        return SimpleNamespace(returncode=1 if "-C" in args else 0)

    service = SimpleNamespace(
        settings=SimpleNamespace(vpn_address="10.78.0.1", vpn_cidr="10.78.0.0/24"),
        gateway_key=lambda: ("private", "public"),
    )
    gateway = Gateway(service, run)
    try:
        gateway.start()
        peer = Device(
            id="d",
            userId="u",
            name="Laptop",
            publicKey="client",
            address="10.78.0.2",
            revoked=False,
            expiresAt=time.time() + 100,
        )
        gateway.sync([peer])
        assert [
            "iptables",
            "-w",
            "-I",
            "FORWARD",
            "1",
            "-i",
            "wg-access",
            "-j",
            "DROP",
        ] in calls
        accept = [
            c
            for c in calls
            if c[:4] == ["iptables", "-w", "-A", gateway.chain] and c[-1] == "ACCEPT"
        ]
        assert {c[c.index("--dport") + 1] for c in accept} == {"8000", "53"}
        assert all("--match-set" in c for c in accept)
        assert "AllowedIPs = 10.78.0.2/32" in configs[-1]
        assert any(
            c[:3] == ["ipset", "add", gateway.peers_set + "-next"]
            and c[-2] == "timeout"
            and int(c[-1]) <= 10
            for c in calls
        )
        gateway.sync([])
        assert "[Peer]" not in configs[-1]
        assert any(c[:2] == ["ipset", "swap"] for c in calls)
    finally:
        gateway.close()
