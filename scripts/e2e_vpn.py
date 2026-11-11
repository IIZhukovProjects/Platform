"""Run inside an isolated NET_ADMIN Linux client container, never on the host."""

import json
import os
import socket
import struct
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
from platform_cli.client import Client, private_write
from platform_cli.main import execute, parser
from platform_cli.vpn import keys


def run(*args):
    subprocess.run(list(args), check=True, stdout=subprocess.DEVNULL)


def main():
    public_url = os.environ["PLATFORM_VPN_TEST_URL"]
    with tempfile.TemporaryDirectory(prefix="platform-vpn-client-") as directory:
        root = Path(directory)
        client = Client()
        try:
            for _ in range(30):
                try:
                    client.login(
                        public_url, "admin", "PlatformDemo2026!", insecure=True
                    )
                    break
                except httpx.HTTPError:
                    time.sleep(1)
            else:
                raise RuntimeError("Fixture API did not become ready")
            private, public = keys(root / "key.json")
            info = client.request(
                "POST",
                "/me/vpn/devices",
                {"name": "Linux E2E", "publicKey": public},
                vpn=False,
            )
            config = root / "wg.conf"
            private_write(
                config,
                "[Interface]\nPrivateKey = "
                + private
                + "\n\n[Peer]\nPublicKey = "
                + info["gatewayPublicKey"]
                + "\nEndpoint = "
                + info["endpoint"]
                + "\nAllowedIPs = "
                + info["gatewayAddress"]
                + "/32\nPersistentKeepalive = 25\n",
            )
            run("ip", "link", "add", "wg-client", "type", "wireguard")
            run(
                "ip",
                "address",
                "add",
                info["device"]["address"] + "/32",
                "dev",
                "wg-client",
            )
            run("wg", "setconf", "wg-client", str(config))
            run("ip", "link", "set", "wg-client", "mtu", "1280", "up")
            run(
                "ip", "route", "add", info["gatewayAddress"] + "/32", "dev", "wg-client"
            )
            client.state.update(apiUrl=info["apiUrl"], deviceId=info["device"]["id"])
            private_write(root / "credentials.json", json.dumps(client.state))
            for _ in range(15):
                try:
                    client.request("GET", "/bootstrap")
                    break
                except httpx.HTTPError:
                    time.sleep(1)
            else:
                raise RuntimeError("WireGuard API was unreachable")
            print(
                "PASS: real WireGuard handshake and authenticated API over tunnel",
                flush=True,
            )
            assert (
                execute(
                    parser().parse_args(
                        [
                            "--config-dir",
                            str(root),
                            "vps",
                            "exec",
                            "vps_lectify",
                            "--",
                            "echo",
                            "vpn-e2e",
                        ]
                    ),
                    client,
                )
                == 0
            )
            events = client.request("GET", "/me/vpn/audit-events")
            assert any(
                e["operationId"]
                and e["actorUserId"] == client.state["userId"]
                and e["deviceId"] == client.state["deviceId"]
                and e["status"] == 202
                for e in events
            )
            print(
                "PASS: CLI command, synthetic agent receipt and user/device audit",
                flush=True,
            )
            headers = {
                "Cookie": "platform_session=" + client.state["session"],
                "X-Platform-Device-Id": client.state["deviceId"],
                "X-Forwarded-For": info["device"]["address"],
            }
            result = client.http.get(
                public_url + "/api/v1/vps/vps_lectify", headers=headers
            )
            assert result.status_code == 403
            print(
                "PASS: device identity cannot be used outside VPN or spoofed by headers",
                flush=True,
            )
            # Query the real VPN DNS listener without changing container/host DNS settings.
            labels = (
                b"".join(
                    bytes([len(x)]) + x.encode()
                    for x in ["api", "platform", "internal"]
                )
                + b"\0"
            )
            packet = (
                struct.pack("!HHHHHH", 123, 0x100, 1, 0, 0, 0)
                + labels
                + struct.pack("!HH", 1, 1)
            )
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as dns:
                dns.settimeout(3)
                dns.sendto(packet, (info["dns"], 53))
                answer, _ = dns.recvfrom(4096)
                assert socket.inet_aton(info["gatewayAddress"]) in answer
            print("PASS: private DNS over VPN", flush=True)
            client.request(
                "DELETE", "/me/vpn/devices/" + client.state["deviceId"], vpn=False
            )
            for _ in range(10):
                time.sleep(1)
                try:
                    with httpx.Client(timeout=1, trust_env=False) as probe:
                        probe.get(info["apiUrl"] + "/healthz")
                except httpx.HTTPError:
                    break
            else:
                raise RuntimeError("Revoked peer retained network access")
            print("PASS: revoked peer loses network access", flush=True)
            # Renew the same peer, then abruptly kill the controller. The kernel
            # keeps WireGuard running, but autonomous firewall TTL must close access.
            renewed = client.request(
                "POST",
                "/me/vpn/devices",
                {"name": "Linux E2E", "publicKey": public},
                vpn=False,
            )
            assert renewed["device"]["id"] == client.state["deviceId"]
            for _ in range(15):
                try:
                    with httpx.Client(timeout=1, trust_env=False) as probe:
                        response = probe.get(info["apiUrl"] + "/healthz")
                        assert response.status_code == 200
                    break
                except httpx.HTTPError:
                    time.sleep(1)
            else:
                raise RuntimeError("Renewed peer did not recover")
            assert (
                client.http.post(public_url + "/__mock__/vpn/kill-gateway").status_code
                == 200
            )
            for _ in range(15):
                time.sleep(1)
                try:
                    with httpx.Client(timeout=1, trust_env=False) as probe:
                        probe.get(info["apiUrl"] + "/healthz")
                except httpx.HTTPError:
                    break
            else:
                raise RuntimeError("Gateway crash did not expire firewall access")
            print(
                "PASS: gateway crash expires access without a running controller",
                flush=True,
            )
        finally:
            client.close()
            subprocess.run(
                ["ip", "link", "del", "wg-client"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


if __name__ == "__main__":
    main()
