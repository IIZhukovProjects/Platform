"""WireGuard access gateway. Own interface/rules only, no server-mesh forwarding."""

import math
import os
import subprocess
import tempfile
import time
from pathlib import Path


class Gateway:
    interface = "wg-access"
    chain = "PLATFORM-VPN-IN"
    peers_set = "platform-vpn-live"

    def __init__(self, service, run=subprocess.run):
        self.service, self.run = service, run
        self.directory = tempfile.TemporaryDirectory(prefix="platform-vpn-")

    def command(self, *argv, input=None, check=True):
        return self.run(
            list(argv),
            input=input,
            text=True,
            check=check,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=10,
        )

    def firewall(self):
        self.command(
            "ipset",
            "create",
            self.peers_set,
            "hash:ip",
            "family",
            "inet",
            "timeout",
            "10",
            "-exist",
        )
        self.command("iptables", "-w", "-N", self.chain, check=False)
        # A dedicated chain is flushed only at startup while the new interface is down.
        self.command("iptables", "-w", "-F", self.chain)
        for protocol, port in (("tcp", "8000"), ("udp", "53"), ("tcp", "53")):
            self.command(
                "iptables",
                "-w",
                "-A",
                self.chain,
                "-d",
                self.service.settings.vpn_address,
                "-m",
                "set",
                "--match-set",
                self.peers_set,
                "src",
                "-p",
                protocol,
                "--dport",
                port,
                "-j",
                "ACCEPT",
            )
        self.command("iptables", "-w", "-A", self.chain, "-j", "DROP")
        for chain, destination in (("INPUT", self.chain), ("FORWARD", "DROP")):
            rule = ("-i", self.interface, "-j", destination)
            result = self.command("iptables", "-w", "-C", chain, *rule, check=False)
            if result.returncode:
                self.command("iptables", "-w", "-I", chain, "1", *rule)

    def start(self):
        # A restart closes any previous interface before refreshing its firewall.
        self.command("ip", "link", "del", self.interface, check=False)
        self.command("ipset", "flush", self.peers_set, check=False)
        self.firewall()
        result = self.command(
            "ip", "link", "add", self.interface, "type", "wireguard", check=False
        )
        if result.returncode:
            self.command("wireguard-go", self.interface)
        settings = self.service.settings
        self.command(
            "ip",
            "address",
            "add",
            settings.vpn_address + "/" + settings.vpn_cidr.split("/")[1],
            "dev",
            self.interface,
        )
        self.sync([])
        self.command("ip", "link", "set", self.interface, "mtu", "1280", "up")

    def sync(self, peers):
        private, _ = self.service.gateway_key()
        lines = ["[Interface]", "PrivateKey = " + private, "ListenPort = 51821"]
        for peer in peers:
            lines += [
                "",
                "[Peer]",
                "PublicKey = " + peer.publicKey,
                "AllowedIPs = " + peer.address + "/32",
            ]
        path = Path(self.directory.name) / "wg.conf"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(lines) + "\n")
        try:
            self.command("wg", "syncconf", self.interface, str(path))
        finally:
            path.unlink(missing_ok=True)
        # Entries expire even if this worker is killed or loses the database.
        # Use a staging set and atomic swap so refresh never extends revoked leases.
        staging = self.peers_set + "-next"
        self.command(
            "ipset",
            "create",
            staging,
            "hash:ip",
            "family",
            "inet",
            "timeout",
            "10",
            "-exist",
        )
        self.command("ipset", "flush", staging)
        for peer in peers:
            ttl = min(10, math.floor(peer.expiresAt - time.time()))
            if ttl > 0:
                self.command("ipset", "add", staging, peer.address, "timeout", str(ttl))
        self.command("ipset", "swap", staging, self.peers_set)
        self.command("ipset", "flush", staging)

    def close_access(self):
        self.command("ipset", "flush", self.peers_set, check=False)
        self.command("ip", "link", "set", self.interface, "down", check=False)

    def close(self):
        self.close_access()
        self.command("ip", "link", "del", self.interface, check=False)
        self.directory.cleanup()
