"""Process configuration, captured once during application/worker startup."""

from dataclasses import dataclass, field
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import stat


def metrics_sidecar_placements(raw):
    placements = set()
    for spec in filter(None, map(str.strip, raw.split(","))):
        zone, deployment, mesh_ip = spec.split("/")
        address = IPv4Address(mesh_ip)
        if (not re.fullmatch(r"obs_[0-9a-f]{32}", zone) or not re.fullmatch(r"[1-9][0-9]{0,4}", deployment)
                or int(deployment) >= 11000 or not address.is_private or address.is_loopback
                or address.is_link_local or address.is_unspecified):
            raise ValueError("Invalid PLATFORM_METRICS_SIDECARS placement")
        placements.add((zone, int(deployment), str(address)))
    return frozenset(placements)


def primary_only_read_scopes(raw):
    """Explicit zone/scope pairs, independent of dashboard availability settings."""
    if not raw:
        return frozenset()
    scopes = set()
    for spec in raw.split(","):
        match = re.fullmatch(r"(obs_[0-9a-f]{32})/(prj_[0-9a-f]{32}|infrastructure)", spec.strip())
        if not match or match.groups() in scopes:
            raise ValueError("Invalid PLATFORM_OBSERVABILITY_PRIMARY_ONLY_READS scope")
        scopes.add(match.groups())
    return frozenset(scopes)


def metrics_dashboard_policy(state_dir):
    try:
        directory = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open("observability-metrics.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        with os.fdopen(fd, "rb") as stream:
            file = os.fstat(stream.fileno())
            if not stat.S_ISREG(file.st_mode) or file.st_uid != os.geteuid() or stat.S_IMODE(file.st_mode) not in (0o400, 0o600):
                return {}
            data = stream.read(16385)
        if len(data) > 16384:
            return {}
        policy = json.loads(data)
        if (not isinstance(policy, dict) or set(policy) != {"sidecars", "grafanaScopes"}
                or not all(isinstance(value, str) for value in policy.values())):
            return {}
        metrics_sidecar_placements(policy["sidecars"])
        return policy
    except (OSError, ValueError, RecursionError):
        return {}


@dataclass(frozen=True)
class Settings:
    database_url: str | None = None
    encryption_key: str | None = field(default=None, repr=False)
    state_dir: Path = Path(".local/platform")
    control_token: str | None = field(default=None, repr=False)
    ssh_fallback: bool = False
    origins: frozenset[str] = frozenset(
        {
            "http://localhost:8080",
            "http://127.0.0.1:8080",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        }
    )
    public_url: str = "http://localhost:8080"
    grafana_url: str | None = None
    public_s3_host: str | None = None
    grafana_zone_name: str = "Platform observability"
    observability_metrics_sidecars: frozenset[tuple[str, int, str]] = frozenset()
    grafana_available_metrics_scopes: frozenset[str] = frozenset()
    observability_primary_only_reads: frozenset[tuple[str, str]] = frozenset()
    observability_reconcile_vps_ids: frozenset[str] | None = None
    secure_cookies: bool = True
    session_seconds: int = 604800
    session_idle_seconds: int = 86400
    invitation_seconds: int = 86400
    telegram_bot_token: str | None = field(default=None, repr=False)
    telegram_bot_name: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = field(default=None, repr=False)
    smtp_sender: str | None = None
    smtp_starttls: bool = True
    command_wait_seconds: int = 900
    worker_poll_seconds: float = 2.0
    control_workers: int = 4
    control_inspections_per_host: int = 2
    heartbeat_seconds: float = 20
    agent_source: str | None = None
    github_app_id: str | None = None
    github_installation_id: str | None = None
    github_private_key_file: str | None = field(default=None, repr=False)
    mesh_cidr: str = "10.77.0.0/24"
    data_allowed_networks: str = "10.77.0.0/16"
    project_sync_seconds: int = 600
    secret_keyring_file: str | None = field(default=None, repr=False)
    cache_enabled: bool = False
    cache_credentials_file: str | None = field(default=None, repr=False)
    image_registry: str | None = None
    image_registry_credentials_file: str | None = field(default=None, repr=False)
    image_registry_ca_file: str | None = None

    documentation_s3_endpoint: str | None = None
    documentation_s3_bucket: str | None = None
    documentation_s3_credentials_file: str | None = field(default=None, repr=False)
    documentation_s3_region: str = "garage"

    vpn_endpoint: str | None = None
    vpn_cidr: str = "10.78.0.0/24"
    vpn_address: str = "10.78.0.1"
    vpn_lease_seconds: int = 28800

    @classmethod
    def load(cls, env=None):
        e = dict(os.environ if env is None else env)

        def boolean(key, default):
            value = e.get(key, str(default)).lower()
            if value not in ("true", "false"):
                raise ValueError("Invalid boolean setting: " + key)
            return value == "true"

        reconcile_ids = e.get("PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS")
        if reconcile_ids is not None:
            import re
            reconcile_ids = frozenset(value.strip() for value in reconcile_ids.split(",") if value.strip())
            if any(not re.fullmatch(r"vps_[0-9a-f]{32}", value) for value in reconcile_ids):
                raise ValueError("Invalid PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS")

        public_url = e.get("PLATFORM_PUBLIC_URL", "http://localhost:8080").rstrip("/")
        from urllib.parse import urlsplit

        parsed = urlsplit(public_url)
        if (
            parsed.scheme not in ("https", "http")
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or any(c in public_url for c in "\r\n")
        ):
            raise ValueError("Invalid PLATFORM_PUBLIC_URL")
        default_origins = public_url
        grafana_url = e.get("PLATFORM_GRAFANA_URL", "").rstrip("/")
        if grafana_url:
            grafana = urlsplit(grafana_url)
            if (
                parsed.scheme != "https" or grafana.scheme != "https"
                or not grafana.hostname or grafana.hostname == parsed.hostname
                or grafana.username or grafana.password or grafana.path
                or grafana.query or grafana.fragment or not e.get("PLATFORM_ENCRYPTION_KEY")
            ):
                raise ValueError("Grafana requires a distinct HTTPS origin and a shared encryption key")
        if parsed.hostname in ("localhost", "127.0.0.1"):
            default_origins += ",http://localhost:8000,http://127.0.0.1:8000"
        public_s3_host = e.get("PLATFORM_PUBLIC_S3_HOST", "").strip().lower() or None
        state_dir = Path(e.get("PLATFORM_STATE_DIR", ".local/platform"))
        metrics_policy = metrics_dashboard_policy(state_dir) if grafana_url else {}
        settings = cls(
            documentation_s3_endpoint=e.get("PLATFORM_DOCUMENTATION_S3_ENDPOINT") or None,
            documentation_s3_bucket=e.get("PLATFORM_DOCUMENTATION_S3_BUCKET") or None,
            documentation_s3_credentials_file=e.get("PLATFORM_DOCUMENTATION_S3_CREDENTIALS_FILE") or None,
            documentation_s3_region=e.get("PLATFORM_DOCUMENTATION_S3_REGION", "garage"),
            vpn_endpoint=e.get("PLATFORM_VPN_ENDPOINT") or None,
            vpn_cidr=e.get("PLATFORM_VPN_CIDR", "10.78.0.0/24"),
            vpn_address=e.get("PLATFORM_VPN_ADDRESS", "10.78.0.1"),
            vpn_lease_seconds=int(e.get("PLATFORM_VPN_LEASE_SECONDS", 28800)),
            database_url=e.get("DATABASE_URL"),
            mesh_cidr=e.get("PLATFORM_MESH_CIDR", "10.77.0.0/24"),
            data_allowed_networks=e.get("PLATFORM_DATA_ALLOWED_NETWORKS", "10.77.0.0/16"),
            secret_keyring_file=e.get("PLATFORM_SECRET_KEYRING_FILE"),
            cache_enabled=boolean("PLATFORM_CACHE_ENABLED", False),
            cache_credentials_file=e.get("PLATFORM_CACHE_CREDENTIALS_FILE") or None,
            image_registry=e.get("PLATFORM_DELIVERY_REGISTRY") or None,
            image_registry_credentials_file=e.get("PLATFORM_DELIVERY_PULL_CREDENTIAL_FILE") or None,
            image_registry_ca_file=e.get("PLATFORM_IMAGE_REGISTRY_CA_FILE") or None,
            encryption_key=e.get("PLATFORM_ENCRYPTION_KEY"),
            state_dir=state_dir,
            control_token=e.get("PLATFORM_CONTROL_TOKEN"),
            ssh_fallback=boolean("PLATFORM_AGENT_SSH_FALLBACK", False),
            origins=frozenset(
                e.get(
                    "PLATFORM_ALLOWED_ORIGINS",
                    e.get(
                        "PLATFORM_TERMINAL_ORIGINS",
                        default_origins,
                    ),
                ).split(",")
            ),
            public_url=public_url,
            grafana_url=grafana_url or None,
            public_s3_host=public_s3_host,
            grafana_zone_name=e.get("PLATFORM_GRAFANA_ZONE_NAME", "Platform observability"),
            observability_metrics_sidecars=metrics_sidecar_placements(
                e.get("PLATFORM_METRICS_SIDECARS", metrics_policy.get("sidecars", ""))),
            grafana_available_metrics_scopes=frozenset(filter(None, map(str.strip,
                e.get("PLATFORM_GRAFANA_AVAILABLE_METRICS_SCOPES", metrics_policy.get("grafanaScopes", "")).split(",")))),
            observability_primary_only_reads=primary_only_read_scopes(
                e.get("PLATFORM_OBSERVABILITY_PRIMARY_ONLY_READS", "")),
            observability_reconcile_vps_ids=reconcile_ids,
            secure_cookies=boolean("PLATFORM_SECURE_COOKIES", True),
            session_seconds=int(e.get("PLATFORM_SESSION_SECONDS", 604800)),
            session_idle_seconds=int(e.get("PLATFORM_SESSION_IDLE_SECONDS", 86400)),
            invitation_seconds=int(e.get("PLATFORM_INVITATION_SECONDS", 86400)),
            telegram_bot_token=e.get("PLATFORM_TELEGRAM_BOT_TOKEN"),
            telegram_bot_name=e.get("PLATFORM_TELEGRAM_BOT_NAME"),
            smtp_host=e.get("PLATFORM_SMTP_HOST"),
            smtp_port=int(e.get("PLATFORM_SMTP_PORT", 587)),
            smtp_user=e.get("PLATFORM_SMTP_USER"),
            smtp_password=e.get("PLATFORM_SMTP_PASSWORD"),
            smtp_sender=e.get("PLATFORM_SMTP_SENDER"),
            smtp_starttls=boolean("PLATFORM_SMTP_STARTTLS", True),
            command_wait_seconds=int(e.get("PLATFORM_COMMAND_WAIT_SECONDS", 900)),
            worker_poll_seconds=float(e.get("PLATFORM_WORKER_POLL_SECONDS", 2)),
            control_workers=int(e.get("PLATFORM_CONTROL_WORKERS", 4)),
            control_inspections_per_host=int(e.get("PLATFORM_CONTROL_INSPECTIONS_PER_HOST", 2)),
            heartbeat_seconds=float(e.get("PLATFORM_HEARTBEAT_SECONDS", 20)),
            agent_source=e.get("PLATFORM_AGENT_SOURCE"),
            github_app_id=e.get("PLATFORM_GITHUB_APP_ID") or None,
            github_installation_id=e.get("PLATFORM_GITHUB_INSTALLATION_ID") or None,
            github_private_key_file=e.get("PLATFORM_GITHUB_PRIVATE_KEY_FILE"),
            project_sync_seconds=int(e.get("PLATFORM_PROJECT_SYNC_SECONDS", 600)),
        )
        if (
            min(
                settings.session_seconds,
                settings.session_idle_seconds,
                settings.invitation_seconds,
                settings.command_wait_seconds,
            )
            <= 0
        ):
            raise ValueError("Expiration and wait budgets must be positive")
        if not 0 < settings.heartbeat_seconds < 45 or settings.worker_poll_seconds <= 0:
            raise ValueError("Invalid worker intervals")
        if not 1 <= settings.control_workers <= 16:
            raise ValueError("Control worker count must be between 1 and 16")
        if not 1 <= settings.control_inspections_per_host <= 8:
            raise ValueError("Inspection capacity must be between 1 and 8")
        if settings.project_sync_seconds <= 0:
            raise ValueError("Project sync interval must be positive")
        if any(value is not None and (not value.isdigit() or int(value) <= 0)
               for value in (settings.github_app_id, settings.github_installation_id)):
            raise ValueError("GitHub App and installation IDs must be positive integers")
        import ipaddress
        import re
        if public_s3_host and (
            parsed.scheme != "https" or public_s3_host in (parsed.hostname, urlsplit(grafana_url).hostname)
            or "." not in public_s3_host or len(public_s3_host) > 253
            or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                   for part in public_s3_host.split("."))
        ):
            raise ValueError("Public S3 requires a distinct HTTPS hostname")
        pool = ipaddress.ip_network(settings.vpn_cidr)
        address = ipaddress.ip_address(settings.vpn_address)
        if pool.version != 4 or not pool.is_private or not 24 <= pool.prefixlen <= 28 or address not in pool.hosts():
            raise ValueError("VPN requires a private IPv4 /24 through /28 and usable gateway address")
        mesh = ipaddress.ip_network(settings.mesh_cidr)
        if mesh.version != 4 or not mesh.is_private or mesh.is_loopback or mesh.prefixlen != 24:
            raise ValueError("Server mesh requires a private IPv4 /24")
        if pool.overlaps(mesh):
            raise ValueError("Client VPN must be separate from the server mesh")
        if not 60 <= settings.vpn_lease_seconds <= 86400:
            raise ValueError("VPN lease must be 60..86400 seconds")
        if settings.vpn_endpoint and not re.fullmatch(r"[A-Za-z0-9.-]+:51821", settings.vpn_endpoint):
            raise ValueError("VPN endpoint must be hostname-or-IPv4:51821")
        return settings
