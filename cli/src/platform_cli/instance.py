"""Install and roll out named Platform installations from immutable Git revisions."""

import fcntl
import getpass
import hashlib
import ipaddress
import json
import re
import socket
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
from uuid import uuid4

import paramiko

from .client import ClientError, private_write
from .instance_ssh import open_host

NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
SHA = re.compile(r"[0-9a-f]{40}")
SOURCE_REPOSITORY = 'https://github.com/IIZhukovProjects/Platform.git'
DOMAIN = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
ARCHIVE_PATHS = (".dockerignore", "agent", "backend", "deploy", "frontend")
WORKERS = {
    "vps": "platform_vps_worker.main",
    "projects": "platform_projects_worker.main",
    "data-access": "platform_data_access_worker.main",
    "data-infra": "platform_data_infra_worker.main",
    "delivery": "platform_delivery_worker.main",
    "documentation": "platform_documentation_worker.main",
}


def validated_ip(value):
    ip = ipaddress.IPv4Address(value)
    if ip.is_unspecified or ip.is_loopback or ip.is_multicast:
        raise ClientError("Enter a reachable VPS IPv4 address")
    return str(ip)


@dataclass
class Topology:
    name: str
    hosts: list[str]
    database: list[str]
    replicas: list[str]
    backups: list[str]
    edge: str
    observability: str
    domain: str = ""
    jump: str = ""
    ingress: list[str] | None = None
    acme_email: str = ""
    private: bool = False
    grafana_domain: str = ""
    s3_domain: str = ""
    worker_hosts: list[str] | None = None
    builder_host: str | None = None

    def __post_init__(self):
        if not NAME.fullmatch(self.name):
            raise ClientError(
                "Installation name must contain 1–32 lowercase letters, digits or hyphens"
            )
        if not self.hosts or len(set(self.hosts)) != len(self.hosts):
            raise ClientError("Select distinct VPS addresses")
        for host in self.hosts:
            validated_ip(host)
        if len(self.database) not in (1, 3):
            raise ClientError("PostgreSQL requires one VPS or three VPS for HA")
        if self.worker_hosts is not None and not self.worker_hosts:
            raise ClientError("Select at least one platform worker VPS")
        if self.builder_host is not None and self.builder_host not in self.hosts:
            raise ClientError('Builder VPS must belong to this installation')
        for selection in (self.database, self.replicas, self.backups, self.worker_targets):
            if len(set(selection)) != len(selection) or set(selection) - set(
                self.hosts
            ):
                raise ClientError(
                    "Selections must use distinct addresses from the VPS list"
                )
        if not self.replicas or {self.edge, self.observability} - set(self.hosts):
            raise ClientError(
                "Select platform replicas, an ingress host and an observability host"
            )
        if self.jump and self.jump not in self.hosts:
            raise ClientError("SSH jump host must be part of the installation")
        if self.domain and (
            len(self.domain) > 253 or not DOMAIN.fullmatch(self.domain)
        ):
            raise ClientError("Invalid public domain")

        if self.grafana_domain and (
            not self.domain
            or not DOMAIN.fullmatch(self.grafana_domain)
            or len(self.grafana_domain) > 253
            or self.grafana_domain == self.domain
        ):
            raise ClientError("Enter a distinct public domain for Grafana")
        if self.s3_domain and (
            not self.domain or len(self.s3_domain) > 253 or not DOMAIN.fullmatch(self.s3_domain)
            or self.s3_domain in (self.domain, self.grafana_domain)
        ):
            raise ClientError("Enter a distinct public domain for S3")
        if self.private and self.domain:
            raise ClientError("Private mode does not take a public domain")
        if self.ingress is None:
            self.ingress = [self.edge]
        if (
            not self.ingress
            or len(set(self.ingress)) != len(self.ingress)
            or set(self.ingress) - set(self.hosts)
        ):
            raise ClientError("Select distinct ingress VPS from the VPS list")
        if self.edge not in self.ingress:
            raise ClientError("The default edge must belong to the ingress pool")
        if len(self.ingress) > 1 and not self.domain:
            raise ClientError("Multi-node ingress requires a public domain")
        if self.domain and not re.fullmatch(
            r"[^\s@]+@[^\s@]+\.[^\s@]+", self.acme_email
        ):
            raise ClientError("Enter an email address for ACME")

    @property
    def worker_targets(self):
        return self.replicas if self.worker_hosts is None else self.worker_hosts

    @property
    def service_hosts(self):
        return list(dict.fromkeys([*self.worker_targets, *self.replicas]))

    def validate_dns(self, *, include_s3=True):
        if not self.domain:
            return
        for domain in filter(None, (self.domain, self.grafana_domain, self.s3_domain if include_s3 else "")):
            addresses = {
                info[4][0] for info in socket.getaddrinfo(domain, None, socket.AF_INET)
            }
            if addresses != set(self.ingress):
                raise ClientError(
                    f"{domain} must resolve to every selected ingress VPS"
                )

    @property
    def hub(self):
        return self.database[0]

    @property
    def root(self):
        return "/opt/platform-installation/" + self.name

    @property
    def url(self):
        if self.private:
            return "http://127.0.0.1:8080"
        return "https://" + (self.domain or self.edge)


def choose(hosts, prompt, default=""):
    values = input(prompt + " [" + default + "]: ").strip() or default
    choices = {str(index): host for index, host in enumerate(hosts, 1)}
    choices.update({host: host for host in hosts})
    try:
        return [choices[item.strip()] for item in values.split(",")] if values else []
    except KeyError:
        raise ClientError(
            "Enter VPS numbers or IPv4 addresses separated with commas"
        ) from None


def choose_one(hosts, prompt, default):
    selected = choose(hosts, prompt, default)
    if len(selected) != 1:
        raise ClientError("Select exactly one VPS")
    return selected[0]


def wizard(name, addresses=None, known_passwords=None):
    print("Enter VPS IP addresses, one per line. Submit an empty line when done.")
    hosts, passwords = [], {}
    supplied = iter(addresses) if addresses else None
    while address := (next(supplied, '') if supplied is not None else input(f"VPS {len(hosts) + 1}: ").strip()):
        address = validated_ip(address)
        if address in passwords:
            raise ClientError("VPS has already been entered")
        hosts.append(address)
        passwords[address] = (known_passwords or {}).get(address) or getpass.getpass(f"root password for {address}: ")
    if not hosts:
        raise ClientError("Add at least one VPS")
    print(
        "VPS: " + ", ".join(f"{index} = {host}" for index, host in enumerate(hosts, 1))
    )
    database = choose(hosts, "PostgreSQL VPS (one, or three for replication)", "1")
    replicas = choose(hosts, "Platform replicas (one per selected VPS)", "1")
    backups = choose(hosts, "PostgreSQL backup VPS (empty disables backups)")
    ingress = choose(hosts, "Public ingress VPS (one or more)", "1")
    if not ingress:
        raise ClientError("Select at least one ingress VPS")
    edge = ingress[0]
    observability = choose_one(hosts, "Observability VPS", "1")
    jump = choose(hosts, "SSH jump VPS (empty for direct connections)")
    if len(jump) > 1:
        raise ClientError("Select at most one SSH jump VPS")
    domain = (
        input("Public domain (blank for IP, dash for private): ")
        .strip()
        .lower()
        .rstrip(".")
    )
    private = domain == "-"
    if private:
        domain = ""
    grafana_domain = (
        input("Grafana domain (blank for private Grafana): ")
        .strip()
        .lower()
        .rstrip(".")
        if domain
        else ""
    )
    email = input("ACME email: ").strip() if domain else ""
    return Topology(
        name,
        hosts,
        database,
        replicas,
        backups,
        edge,
        observability,
        domain,
        next(iter(jump), ""),
        ingress,
        email,
        private,
        grafana_domain,
    ), passwords


@contextmanager
def connections(topology, passwords, pins):
    with ExitStack() as stack:
        nodes = {}
        for address in dict.fromkeys([topology.jump, *topology.hosts]):
            if not address:
                continue
            route = nodes[topology.jump].client if topology.jump in nodes else None
            try:
                node = open_host(
                    address,
                    passwords[address],
                    bastion=route,
                    expected=pins.get(address),
                    confirm=lambda host, key: (
                        input(f"Confirm SSH key {host} {key} [yes/no]: ") == "yes"
                    ),
                )
            except paramiko.SSHException:
                raise ClientError(f"SSH connection failed for {address}") from None
            nodes[address] = node
            stack.callback(node.client.close)
        yield nodes


@contextmanager
def release(repo, commit, *, helper_only=False):
    def git(*args, allow_missing=False, **kwargs):
        try:
            return subprocess.run(
                ["git", "-C", str(repo), *args], check=not allow_missing, **kwargs
            )
        except (OSError, subprocess.CalledProcessError):
            raise ClientError("Git failed: " + args[0]) from None

    if not commit:
        result = git(
            "ls-remote",
            "--exit-code",
            "origin",
            "refs/heads/main",
            allow_missing=True,
            capture_output=True,
        )
        if result.returncode == 2:
            commit = "refs/heads/main"
        else:
            git("fetch", "origin", "refs/heads/main")
            commit = "FETCH_HEAD"
    if commit.startswith("-"):
        raise ClientError("Expected a Git commit or ref")
    if git('cat-file', '-e', commit + '^{commit}', allow_missing=True, capture_output=True).returncode:
        git('fetch', 'origin', commit)
        commit = 'FETCH_HEAD'
    sha = git(
        "rev-parse",
        "--verify",
        "--end-of-options",
        commit + "^{commit}",
        capture_output=True,
        text=True,
    ).stdout.strip()
    if not SHA.fullmatch(sha):
        raise ClientError("Cannot resolve Git commit")
    with tempfile.TemporaryDirectory(prefix="platform-release-") as directory:
        if helper_only:
            helper = Path(directory) / 'rollout.py'
            helper.write_bytes(git('show', sha + ':cli/src/platform_cli/instance_remote.py', capture_output=True).stdout)
            helper.chmod(0o600)
            yield sha, None, helper
            return
        archive = Path(directory) / "source.tgz"
        git(
            "archive",
            "--format=tar.gz",
            "--output=" + str(archive),
            sha,
            "--",
            *ARCHIVE_PATHS,
        )
        try:
            prepare = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "show",
                    sha + ":deploy/installation/prepare.sh",
                ],
                check=True,
                capture_output=True,
            ).stdout
        except subprocess.CalledProcessError:
            raise ClientError(
                "Selected revision must include the installation runtime"
            ) from None
        yield sha, archive, prepare


def cached_source(directory, url):
    """The installed CLI can fetch sources without an existing working tree."""
    if not url or url.startswith('-'):
        raise ClientError('Invalid source Git URL')
    root = Path(directory) / 'sources'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = root / hashlib.sha256(url.encode()).hexdigest()[:20]
    if target.is_symlink():
        raise ClientError('Refusing symlink in source cache')
    if not target.exists():
        try:
            subprocess.run(['git', 'clone', '--bare', '--', url, str(target)], check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError):
            raise ClientError('Cannot populate local source cache') from None
    return target


def poll(label, fetch, success, timeout=1200, delay=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = fetch()
        if success(value):
            return value
        time.sleep(delay)
    raise ClientError(f"Timed out waiting for {label}")


class Control:
    def __init__(self, http, name):
        self.http, self.name = http, name

    def request(
        self, method, path, body=None, *, revision=None, key=None, retry_conflict=False
    ):
        headers = {"Idempotency-Key": self.name + "-" + (key or uuid4().hex)}
        if revision is not None:
            headers["If-Match"] = str(revision)
        response = self.http.request(
            method, "/api/v1" + path, json=body, headers=headers
        )
        if retry_conflict and response.status_code == 409:
            return None
        if response.is_error:
            try:
                error = response.json()
                if isinstance(error.get("detail"), list):
                    detail = ", ".join(
                        ".".join(map(str, item.get("loc", ())))
                        for item in error["detail"]
                    )
                else:
                    detail = ""
            except (ValueError, AttributeError):
                detail = ""
            raise ClientError(
                f"{method} {path} returned HTTP {response.status_code} {detail}".rstrip()
            )
        return response.json() if response.content else None

    def wait(self, response, kind):
        if kind == "operations":
            ident = response["data"]["id"]

            def load():
                return self.request("GET", f"/operations/{ident}")["entities"][
                    "operations"
                ][ident]
        else:
            ident = response["id"]

            def load():
                return self.request("GET", f"/{kind}/{ident}")

        def finished(value):
            status = value["status"]
            if status in (
                "failed",
                "cancelled",
                "needs-attention",
                "needs_attention",
                "stale",
                "outcome-unknown",
            ):
                raise ClientError(f"{kind} {ident}: {status}")
            return status == "succeeded"

        return poll(ident, load, finished)

    def cluster(self, name, kind, hosts, *, profile="single", bindings=(), targets=()):
        cluster = self.request(
            "POST",
            "/data-clusters",
            {
                "name": name,
                "kind": kind,
                "engine": "garage" if kind == "s3" else kind,
                "management": "managed",
                "profile": profile,
                "bindings": list(bindings),
            },
        )
        plan = poll(
            cluster["id"],
            lambda: self.request(
                "POST",
                f"/data-clusters/{cluster['id']}/placement-plans",
                {
                    "vpsIds": hosts,
                    "cpu": 0.25,
                    "memoryBytes": 256 * 1024**2,
                    "diskBytes": 2 * 1024**3,
                    "backupTargetIds": list(targets),
                },
                retry_conflict=True,
            ),
            bool,
            timeout=180,
        )
        self.wait(
            self.request(
                "POST",
                f"/data-placement-plans/{plan['id']}/apply",
                {"specHash": plan["specHash"]},
                revision=plan["revision"],
            ),
            "data-infra-jobs",
        )
        return self.request("GET", f"/data-clusters/{cluster['id']}")


def add_commands(sub):
    actions = sub.add_parser("instance").add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    resume = actions.add_parser('resume', help='Verify and finish an already scheduled rollout without resubmitting it')
    resume.add_argument('name')
    resume.add_argument('rollout', nargs='?', default='latest')
    standby = actions.add_parser("attach-standby")
    standby.add_argument("name")
    standby.add_argument("address", help="Existing VPS IPv4 address")
    replica = actions.add_parser('replica', help='Change API/UI placement without rebuilding or changing workers').add_subparsers(dest='replica_action', required=True)
    for action in ('add', 'remove'):
        command = replica.add_parser(action)
        command.add_argument('name')
        command.add_argument('address')
        command.add_argument('--from', dest='source', required=True, help='Healthy existing replica with the shared installation configuration')
        command.add_argument('--repo', type=Path)
        command.add_argument('--repository')
        command.add_argument('--commit', help='Committed CLI helper revision; never selects application code')
        command.add_argument('--adopt-retired-runtime', action='store_true', help='Explicitly archive old definitions only when every project container is absent')
        command.add_argument('--replace-retired-configuration', action='store_true', help='Back up and replace retired configuration only after proving no container mounts it')
        command.add_argument('--api-memory', type=int, default=512 * 1024**2, help='Minimum API memory reservation for admission, in bytes; preserves runtime limits')
        command.add_argument('--ui-memory', type=int, default=128 * 1024**2, help='Minimum UI memory reservation for admission, in bytes; preserves runtime limits')
        command.add_argument('--api-cpus', type=float, default=1.0, help='Minimum API CPU reservation for admission; preserves runtime limits')
        command.add_argument('--ui-cpus', type=float, default=0.25, help='Minimum UI CPU reservation for admission; preserves runtime limits')
        command.add_argument('--password-file', action='append', metavar='VPS=FILE')
        command.add_argument('--identity-file', action='append', metavar='VPS=FILE')
    for action in ('resume', 'rollback'):
        command = replica.add_parser(action)
        command.add_argument('name')
        command.add_argument('rollout')
    for action in ("install", "redeploy"):
        command = actions.add_parser(action)
        command.add_argument("name")
        command.add_argument('--repo', type=Path, help='Local Git checkout; remembered for later redeploys')
        command.add_argument('--repository', help='Source Git URL for the local cache; defaults to the Platform repository')
        command.add_argument("--s3-domain", help="Dedicated HTTPS origin for public S3 objects")
        command.add_argument(
            "--commit", help="Git ref or SHA; with --configuration-only selects helper code only. Default: fetch origin main."
        )
        if action == "install":
            command.add_argument('--hosts', nargs='+', help='VPS IPv4 addresses; remaining settings are requested once')
            command.add_argument(
                "--codegen-wheels",
                type=Path,
                help="Directory with release wheels and SHA256SUMS",
            )
        else:
            command.add_argument("--single-replica", action="store_true")
            command.add_argument('--component', choices=('all', 'ui', 'api', 'workers', 'vps', 'delivery', 'projects', 'documentation', 'data-access', 'data-infra', 'vpn'), default='all')
            command.add_argument('--on', nargs='+', help='Redeploy only selected VPS addresses')
            command.add_argument('--recovery', action='store_true', help='SSH recovery without a running API; save local and host rollout journals')
            command.add_argument('--no-auto-rollback', action='store_true',
                help='Single VPS only: leave rollback to the operator if confirmation is interrupted')
            command.add_argument('--remove-source-overrides', action='store_true', help='Remove reviewed Python/static source bind overrides on updated services')
            command.add_argument('--observability-reconcile-vps-ids', metavar='VPS_ID,...',
                help='VPS-worker only: restrict observability host changes; empty string disables reconciliation')
            command.add_argument('--configure-registry-pull', action='store_true',
                help='One VPS-worker only: stage registryPull files from the local profile into its existing /state bind')
            command.add_argument('--cache-enabled', choices=('true', 'false'),
                help='API-only shared cache toggle; uses /state/platform-cache.json')
            command.add_argument('--sync-database-endpoint', action='store_true',
                help='Selected data/project/delivery worker only: use the verified canonical database endpoint')
            command.add_argument('--build-locally', action='store_true',
                help='UI only: build the immutable source archive as linux/amd64 locally')
            command.add_argument('--configuration-only', action='store_true',
                help='One existing worker/VPS with --sync-database-endpoint only; no code or image update')
        command.add_argument('--password-file', action='append', metavar='VPS=FILE', help='Local root password file; saved as a file reference')
        command.add_argument('--identity-file', action='append', metavar='VPS=FILE', help='Local SSH private key; saved as a file reference')


def execute_instance(args):
    directory = args.config_dir / "instances"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.action == "list":
        print(
            json.dumps(
                [
                    json.loads(path.read_text())
                    for path in sorted(directory.glob("*.json"))
                ],
                indent=2,
            )
        )
        return 0
    if not NAME.fullmatch(args.name):
        raise ClientError("Invalid instance name")
    path = directory / (args.name + ".json")
    with (directory / (args.name + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ClientError(
                "Another command is operating on this installation"
            ) from None
        return run_instance(args, path, directory)


def run_instance(args, path, directory):
    from .instance_access import AccessProfile, credential_arguments
    profile = AccessProfile(args.config_dir, args.name)
    if args.action in ('install', 'redeploy') or args.action == 'replica' and args.replica_action in ('add', 'remove'):
        if args.repo:
            profile.data['repo'] = str(args.repo.expanduser().resolve())
        if args.repository:
            profile.data['repository'] = args.repository
            profile.data.pop('repo', None)
        repo = Path(profile.data['repo']) if profile.data.get('repo') else cached_source(args.config_dir, profile.data.get('repository', SOURCE_REPOSITORY))
        profile.save()
    if args.action == "install":
        if path.exists():
            raise ClientError(
                "Instance already registered. Use platform instance redeploy."
            )
        supplied = {}
        for item in getattr(args, 'password_file', None) or []:
            address, separator, filename = item.partition('=')
            if not separator:
                raise ClientError('Expected VPS=FILE for --password-file')
            supplied[validated_ip(address)] = Path(filename).expanduser().read_text().strip()
        topology, passwords = wizard(args.name, getattr(args, 'hosts', None), supplied)
        state = {}
    else:
        if not path.exists():
            raise ClientError("Unknown instance. Run platform instance list.")
        state = json.loads(path.read_text())
        topology = Topology(
            **{
                field.name: state[field.name]
                for field in fields(Topology)
                if field.name in state
            }
        )
        passwords = {}
    credentials = credential_arguments(args, profile, topology.hosts)
    if args.action == 'replica':
        from . import instance_replicas
        if args.replica_action in ('resume', 'rollback'):
            instance_replicas.resume(args, topology, state, profile, rollback=args.replica_action == 'rollback')
        else:
            for address in (args.source, args.address):
                if address in credentials:
                    profile.data['hosts'][address] = credentials[address]
            instance_replicas.run(args, topology, state, profile, repo)
        private_write(path, json.dumps(state, indent=2) + '\n')
        return 0
    if args.action == 'resume':
        from .instance_update import resume
        resume(args, topology, state, profile)
        private_write(path, json.dumps(state, indent=2) + '\n')
        return 0
    if args.action == 'redeploy':
        from .instance_update import redeploy
        targets = args.on or (topology.replicas if args.component in ('ui', 'api', 'vpn') else topology.service_hosts)
        for host in dict.fromkeys([*targets, *([] if args.recovery else topology.replicas[:1])]):
            if host not in credentials:
                credentials[host] = {'password': getpass.getpass(f'root password for {host}: ')}
            profile.data['hosts'][host] = credentials[host]
        profile.save()
        if args.single_replica:
            raise ClientError('Replica removal is a placement change; update placement separately before an image-only redeploy')
        if args.s3_domain and args.s3_domain != topology.s3_domain:
            raise ClientError('Configure routing separately before an image-only redeploy')
        if getattr(args, 'configuration_only', False):
            with release(repo, args.commit, helper_only=True) as (sha, _, helper):
                redeploy(args, topology, state, profile, sha, None, helper=helper)
        else:
            with release(repo, args.commit) as (sha, archive, _):
                redeploy(args, topology, state, profile, sha, archive)
        private_write(path, json.dumps(state, indent=2) + '\n')
        return 0
    if args.action == 'install':
        for host in topology.hosts:
            credentials.setdefault(host, {'password': passwords[host]})
    else:
        for host in topology.hosts:
            if host not in credentials:
                credentials[host] = {'password': getpass.getpass(f'root password for {host}: ')}
    for host, credential in credentials.items():
        if credential.get('passwordFile'):
            passwords[host] = Path(credential['passwordFile']).read_text().strip()
        elif credential.get('password'):
            passwords[host] = credential['password']
    if getattr(args, "s3_domain", None):
        topology.s3_domain = args.s3_domain.strip().lower().rstrip(".")
        topology.__post_init__()
    topology.validate_dns(include_s3=args.action == "install" or bool(getattr(args, "s3_domain", None)))
    if args.action == "attach-standby":
        from .installation import Installation
        from .postgres_standby import attach

        with connections(topology, passwords, state.get("pins", {})) as nodes:
            installation = Installation(topology, nodes, state["commit"])
            values = installation.read_config()
            with installation.control(topology.replicas[0], values["PLATFORM_CONTROL_TOKEN"]) as api:
                state["databaseStandby"] = attach(installation, api, state, validated_ip(args.address))
            private_write(path, json.dumps(state, indent=2) + "\n")
        print(f"{topology.name} standby {state['databaseStandby']['standby']} streaming")
        return 0
    removed = []
    if getattr(args, "single_replica", False):
        removed = topology.replicas[1:]
        topology.replicas = topology.replicas[:1]
    with (
        release(repo, args.commit) as (sha, archive, prepare),
        profile.connect(topology.hosts, pins=state.get('pins', {}), credentials=credentials,
            jump=topology.jump, confirm=lambda host, key: input(f'Confirm SSH key {host} {key} [yes/no]: ') == 'yes') as nodes,
    ):
        from .installation import Installation

        installation = Installation(topology, nodes, sha)
        def remember_configuration(values):
            profile.data['configuration'] = values
            profile.data['controlToken'] = values['PLATFORM_CONTROL_TOKEN']
            profile.data['runtimeId'] = installation.id
            profile.data['url'] = topology.url
            profile.save()
        installation.configuration_saved = remember_configuration
        installation.stage(archive, prepare, initial=args.action == "install")
        if args.action == "install":
            state, invite = installation.install(passwords, args.codegen_wheels)
            profile.data['configuration'] = installation.read_config()
            profile.data['controlToken'] = profile.data['configuration']['PLATFORM_CONTROL_TOKEN']
            profile.data['runtimeId'] = installation.id
            profile.data['url'] = topology.url
            profile.save()
            private_write(path, json.dumps(state, indent=2) + "\n")
            invite_path = directory / (args.name + ".invite")
            private_write(invite_path, invite + "\n")
            print("Administrator invitation: " + invite)
        else:
            installation.redeploy(state)
            if removed:
                installation.consolidate(state, removed)
                state["replicas"] = topology.replicas
            state["commit"] = sha
            state["s3_domain"] = topology.s3_domain
            private_write(path, json.dumps(state, indent=2) + "\n")
            if topology.s3_domain:
                from .installation_ingress import configure_public_s3

                token = installation.read_config()["PLATFORM_CONTROL_TOKEN"]
                with installation.control(topology.replicas[0], token) as api:
                    configure_public_s3(api, topology, state["hostsState"])
    print(f"{topology.name} {sha} {topology.url}")
    return 0
