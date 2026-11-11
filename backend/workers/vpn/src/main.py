"""One gateway per mesh network namespace; API replicas share its database."""

import logging
import signal
import subprocess
import threading
from pathlib import Path

from platform_backend.modules.identity.repository import IdentityRepository
from platform_backend.modules.network.repository import NetworkRepository
from platform_backend.modules.network.service import NetworkService
from platform_backend.modules.vps.repository import Store

from .gateway import Gateway


def main():
    logging.basicConfig(level=logging.INFO)
    log = logging.getLogger(__name__)
    store = Store()
    if not store.config.vpn_endpoint:
        raise RuntimeError("PLATFORM_VPN_ENDPOINT is required")
    service = NetworkService(
        NetworkRepository(store.engine),
        IdentityRepository(store.engine),
        store.config,
        store.encrypt,
        store.decrypt,
    )
    gateway = Gateway(service)
    stopped = threading.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda *_: stopped.set())
    dns = None
    health = Path("/tmp/platform-vpn-ready")
    try:
        gateway.start()
        config = Path(gateway.directory.name) / "dnsmasq.conf"
        config.write_text(
            "\n".join(
                [
                    "port=53",
                    "bind-interfaces",
                    "listen-address=" + store.config.vpn_address,
                    "no-resolv",
                    "no-hosts",
                    "domain-needed",
                    "cache-size=0",
                    "server=10.77.0.1",
                    "host-record=api.platform.internal," + store.config.vpn_address,
                ]
            )
            + "\n"
        )
        dns = subprocess.Popen(
            ["dnsmasq", "--keep-in-foreground", "--conf-file=" + str(config)]
        )
        while not stopped.is_set():
            try:
                if dns.poll() is not None:
                    raise RuntimeError("VPN DNS process stopped")
                gateway.sync(service.active_peers())
                health.touch()
            except Exception:  # noqa: BLE001 -- fail closed on any refresh failure
                # Do not log keys, SQL bind values, credentials, or request bodies.
                log.error("VPN refresh failed; removing access")
                health.unlink(missing_ok=True)
                gateway.command("ipset", "flush", gateway.peers_set, check=False)
                try:
                    gateway.sync([])
                except Exception:  # noqa: BLE001 -- fail closed on any refresh failure
                    log.error(
                        "Could not clear peers; firewall lease expires within ten seconds"
                    )
            stopped.wait(2)
    finally:
        health.unlink(missing_ok=True)
        gateway.close()
        if dns is not None:
            dns.terminate()
            try:
                dns.wait(timeout=5)
            except subprocess.TimeoutExpired:
                dns.kill()
                dns.wait()
        store.engine.dispose()


if __name__ == "__main__":
    main()
