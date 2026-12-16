import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

AGENT_PORT = 1111


@dataclass(frozen=True)
class Settings:
    state_dir: Path
    token: str = field(repr=False)
    host: str
    port: int
    private_ip: str | None
    wg_network: ipaddress.IPv4Network
    terminal_enabled: bool
    allowed_origins: frozenset[str]
    allowed_services: frozenset[str]
    ingress_config: Path
    process_environment: Mapping[str, str] = field(repr=False)

    @property
    def main_file(self):
        return Path(__file__).resolve().parents[1] / "main.py"

    @property
    def system_environment(self):
        return {**self.process_environment, "DEBIAN_FRONTEND": "noninteractive"}

    def allows_peer(self, address):
        try:
            peer = ipaddress.ip_address(address)
        except ValueError:
            return False
        if self.private_ip:
            return peer in self.wg_network and peer not in (
                self.wg_network.network_address,
                self.wg_network.broadcast_address,
            )
        return peer.is_loopback

    @classmethod
    def load(cls, state_dir=None, token=None, *, require_token=True):
        env = dict(os.environ)
        secret = token or env.get("PLATFORM_AGENT_TOKEN", "")
        if require_token and len(secret) < 24:
            raise RuntimeError(
                "PLATFORM_AGENT_TOKEN must contain at least 24 characters"
            )
        state = Path(
            state_dir
            or env.get("PLATFORM_AGENT_STATE_DIR")
            or env.get("STATE_DIR")
            or Path.home() / ".local/state/platform-agent"
        )
        network = ipaddress.ip_network(
            env.get("PLATFORM_AGENT_WG_CIDR", "10.77.0.0/24")
        )
        if (
            network.version != 4
            or not network.is_private
            or network.is_loopback
            or network.prefixlen != 24
        ):
            raise ValueError("Agent requires a private WireGuard IPv4 /24")
        private = env.get("PLATFORM_AGENT_PRIVATE_IP") or None
        if private:
            address = ipaddress.ip_address(private)
            if address not in network or address in (
                network.network_address,
                network.broadcast_address,
            ):
                raise ValueError(
                    "Agent private IP must belong to the WireGuard network"
                )
        host = env.get("PLATFORM_AGENT_HOST") or private or "127.0.0.1"
        if private:
            if host != private:
                raise ValueError("Agent must bind its WireGuard IP")
        elif not ipaddress.ip_address(host).is_loopback:
            raise ValueError(
                "Local agent must bind loopback; configure WireGuard for remote access"
            )
        port = int(env.get("PLATFORM_AGENT_PORT", str(AGENT_PORT)))
        if port != AGENT_PORT:
            raise ValueError(f"Agent uses reserved service port {AGENT_PORT}")
        process_env = {
            k: env[k] for k in ("PATH", "LANG", "LC_ALL", "HOME") if k in env
        }
        process_env.setdefault(
            "PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        )
        process_env.setdefault("HOME", str(Path.home()))
        return cls(
            state,
            secret,
            host,
            port,
            private,
            network,
            env.get("PLATFORM_AGENT_TERMINAL_ENABLED", "false").lower() == "true",
            frozenset(
                filter(None, env.get("PLATFORM_AGENT_ALLOWED_ORIGINS", "").split(","))
            ),
            frozenset(
                filter(
                    None,
                    env.get("PLATFORM_AGENT_ALLOWED_SERVICES", "docker").split(","),
                )
            ),
            Path(
                env.get(
                    "PLATFORM_AGENT_INGRESS_CONFIG",
                    "/etc/platform-agent/ingress/nginx.conf",
                )
            ),
            process_env,
        )
