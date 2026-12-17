"""Private host supervisor for a source-only promotion.

The controller sends this file and the pinned repository archive over pinned
SSH. The supervisor uses the system Python and runs outside the agent service.
"""

import base64
import ctypes
import fcntl
import gzip
import hashlib
import http.client
import io
import ipaddress
import json
import os
import re
import selectors
import sqlite3
import stat
import subprocess
import sys
import tarfile
import time
from contextlib import closing, contextmanager
from pathlib import Path, PurePosixPath

COMMAND_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
MAX_STATE_PROOF = 512 * 1024 * 1024
UNIT = "platform-agent.service"
GATE = "software-writers.lock"
PENDING_NAME = "software-promotion.pending"
GATE_FEATURE = "software-upgrade-writer-gate-v2"
REGISTRY_FEATURE = "bundle-registry-pull-v1"
MAX_ARCHIVE = 16 * 1024 * 1024
MAX_TREE = 32 * 1024 * 1024
MAX_FILES = 4096
MAX_MESSAGE = 2 * MAX_ARCHIVE + 1024 * 1024
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,90}")
SHA = re.compile(r"[0-9a-f]{64}")
SERVICE_FIELDS = (
    "Id",
    "FragmentPath",
    "DropInPaths",
    "ExecStart",
    "ExecCondition",
    "ExecStartPre",
    "ExecStartPost",
    "ExecStop",
    "ExecStopPost",
    "EnvironmentFiles",
    "KillMode",
    "User",
    "DynamicUser",
    "NeedDaemonReload",
    "RootDirectory",
    "RootImage",
    "PartOf",
    "ConsistsOf",
    "PropagatesStopTo",
    "RuntimeDirectory",
    "StateDirectory",
    "CacheDirectory",
    "LogsDirectory",
    "ConfigurationDirectory",
    "BindsTo",
    "TriggeredBy",
    "Type",
    "OnFailure",
    "OnSuccess",
    "FailureAction",
    "SuccessAction",
    "StartLimitAction",
    "JobTimeoutAction",
)
EMPTY_EXEC_HOOKS = frozenset(
    {"ExecCondition", "ExecStartPre", "ExecStartPost", "ExecStop", "ExecStopPost"}
)
SERVICE_BUS_PATH = "/org/freedesktop/systemd1/unit/platform_2dagent_2eservice"
EXEC_HOOK_TYPE = "a(sasbttttuii)"
RUNTIME_FIELDS = ("ActiveState", "MainPID", "InvocationID")
RECOVERY_PHASES = frozenset({"stopping", "promoted", "starting", "restoring"})
TERMINAL_PHASES = frozenset({"succeeded", "refused", "rolled_back", "needs_attention"})
RECOVERY_TIMEOUT = 240
SUPERVISOR_TIMEOUT = 360
OBSERVE_TIMEOUT = SUPERVISOR_TIMEOUT + 2 * RECOVERY_TIMEOUT + 30


class Refusal(RuntimeError):
    """A stable error code safe for a host receipt and controller audit."""


def require(condition, code):
    if not condition:
        raise Refusal(code)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def sha(content):
    return hashlib.sha256(content).hexdigest()


def trusted(path, *, directory=False, private=False):
    mode = path.lstat()
    right_type = stat.S_ISDIR(mode.st_mode) if directory else stat.S_ISREG(mode.st_mode)
    require(right_type and mode.st_uid == os.geteuid(), "UNTRUSTED_PATH")
    require(not mode.st_mode & (0o077 if private else 0o022), "UNTRUSTED_MODE")
    require(directory or mode.st_nlink == 1, "UNTRUSTED_FILE_LINK")
    return mode


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_private(path, content):
    with path.open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(path.parent)


def durable_json(path, value):
    pending = path.with_name(path.name + ".pending")
    if pending.exists():
        trusted(pending, private=True)
        pending.unlink()
    write_private(pending, canonical(value))
    pending.replace(path)
    sync_directory(path.parent)


def read_private(path):
    mode = trusted(path, private=True)
    require(mode.st_size <= 1024 * 1024, "PRIVATE_METADATA_TOO_LARGE")
    return json.loads(path.read_bytes())


def extract_agent(archive, directory):
    require(len(archive) <= MAX_ARCHIVE, "ARCHIVE_TOO_LARGE")
    directory.mkdir(mode=0o700)
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(archive)) as compressed:
            raw = compressed.read(MAX_TREE + 1)
        require(len(raw) <= MAX_TREE, "ARCHIVE_TOO_LARGE")
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as source:
            names = set()
            for item in source:
                name = PurePosixPath(item.name)
                require(
                    item.isreg()
                    and not item.issparse()
                    and item.size >= 0
                    and not name.is_absolute()
                    and ".." not in name.parts
                    and len(name.parts) > 1
                    and name.parts[0] == "agent"
                    and name.suffix == ".py"
                    and name.as_posix() == item.name
                    and "__pycache__" not in name.parts
                    and len(item.name) <= 300
                    and name not in names
                    and len(names) < MAX_FILES,
                    "UNSAFE_ARCHIVE_MEMBER",
                )
                names.add(name)
                target = directory.joinpath(*name.parts[1:])
                target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                with source.extractfile(item) as stream:
                    content = stream.read(item.size + 1)
                require(len(content) == item.size, "TRUNCATED_ARCHIVE_MEMBER")
                write_private(target, content)
                compile(content, str(name), "exec")
            require(PurePosixPath("agent/main.py") in names, "MISSING_AGENT_MAIN")
    except (OSError, EOFError, tarfile.TarError, SyntaxError) as exc:
        raise Refusal("INVALID_SOURCE_ARCHIVE") from exc
    for folder, _, _ in os.walk(directory, topdown=False):
        sync_directory(Path(folder))
    sync_directory(directory.parent)


def source_tree(root):
    root_mode = trusted(root, directory=True)
    digest = hashlib.sha256()
    size = 0
    count = 0
    for folder, dirs, files in os.walk(root, followlinks=False):
        here = Path(folder)
        for directory in sorted(dirs):
            path = here / directory
            mode = trusted(path, directory=True)
            if directory == "__pycache__":
                # Python can create and rewrite its cache after the switch.
                dirs.remove(directory)
                for cache in path.iterdir():
                    trusted(cache)
                    require(cache.suffix == ".pyc", "UNEXPECTED_CACHE_ENTRY")
            else:
                digest.update(
                    canonical(
                        ["dir", str(path.relative_to(root)), stat.S_IMODE(mode.st_mode)]
                    )
                )
        dirs.sort()
        for filename in sorted(files):
            path = here / filename
            mode = trusted(path)
            count += 1
            size += mode.st_size
            require(count <= MAX_FILES and size <= MAX_TREE, "SOURCE_TREE_TOO_LARGE")
            digest.update(
                canonical(
                    [
                        str(path.relative_to(root)),
                        stat.S_IMODE(mode.st_mode),
                        sha(path.read_bytes()),
                    ]
                )
            )
    require((root / "main.py").is_file(), "MISSING_AGENT_MAIN")
    return [
        root_mode.st_dev,
        root_mode.st_ino,
        stat.S_IMODE(root_mode.st_mode),
        digest.hexdigest(),
    ]


def exchange(left, right):
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise Refusal("ATOMIC_EXCHANGE_UNAVAILABLE") from exc
    rename.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(left), -100, os.fsencode(right), 2) != 0:
        raise Refusal("ATOMIC_EXCHANGE_FAILED")
    sync_directory(left.parent)
    sync_directory(right.parent)


def run(argv, *, seconds=10, output=True):
    env = {"PATH": COMMAND_PATH, "LC_ALL": "C"}
    try:
        if not output:
            subprocess.run(
                argv,
                check=True,
                timeout=seconds,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return b""
        with subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process:
            deadline = time.monotonic() + seconds
            content = bytearray()
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        require(
                            remaining > 0 and selector.select(remaining),
                            "LOCAL_PROBE_TIMED_OUT",
                        )
                        block = os.read(
                            process.stdout.fileno(),
                            min(65536, MAX_TREE + 1 - len(content)),
                        )
                        if not block:
                            break
                        content.extend(block)
                        require(
                            len(content) <= MAX_TREE, "LOCAL_PROBE_OUTPUT_TOO_LARGE"
                        )
                require(
                    process.wait(timeout=max(0, deadline - time.monotonic())) == 0,
                    "LOCAL_SUPERVISOR_COMMAND_FAILED",
                )
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
            return bytes(content)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refusal("LOCAL_SUPERVISOR_COMMAND_FAILED") from exc


def properties(unit, fields):
    fields_arg = ",".join(fields)
    result = run(
        ["systemctl", "show", "--all", "--property=" + fields_arg, unit]
    ).decode()
    values = dict(line.split("=", 1) for line in result.splitlines() if "=" in line)
    missing = set(fields) - values.keys()
    if missing:
        # Some systemctl versions suppress empty typed exec arrays even with
        # --all. An omitted or unknown property alone never proves no hooks.
        require(
            unit == UNIT and missing <= EMPTY_EXEC_HOOKS,
            "SYSTEMD_PROPERTIES_UNAVAILABLE",
        )
        try:
            response = run(
                [
                    "busctl",
                    "--system",
                    "--json=short",
                    "get-property",
                    "org.freedesktop.systemd1",
                    SERVICE_BUS_PATH,
                    "org.freedesktop.systemd1.Service",
                    *sorted(missing),
                ],
                seconds=5,
            )
            hooks = [json.loads(line) for line in response.splitlines()]
        except (ValueError, Refusal):
            raise Refusal("SYSTEMD_PROPERTIES_UNAVAILABLE") from None
        require(
            len(hooks) == len(missing)
            and all(
                isinstance(hook, dict)
                and hook.get("type") == EXEC_HOOK_TYPE
                and isinstance(hook.get("data"), list)
                for hook in hooks
            ),
            "SYSTEMD_PROPERTIES_UNAVAILABLE",
        )
        require(all(not hook["data"] for hook in hooks), "UNSUPPORTED_AGENT_UNIT")
        values.update(dict.fromkeys(missing, ""))
    return {name: values[name] for name in fields}


def snapshot_files(paths):
    protected = {}
    total = 0
    for path in sorted(set(paths)):
        key = str(path)
        try:
            mode = path.lstat()
        except FileNotFoundError:
            protected[key] = None
            continue
        metadata = [stat.S_IMODE(mode.st_mode), mode.st_uid, mode.st_gid]
        if stat.S_ISLNK(mode.st_mode):
            followed = path.stat()
            require(stat.S_ISREG(followed.st_mode), "UNTRUSTED_PROTECTED_LINK")
            metadata.extend([os.readlink(path), stat.S_IMODE(followed.st_mode)])
            mode = followed
        else:
            require(stat.S_ISREG(mode.st_mode), "UNTRUSTED_PROTECTED_FILE")
        total += mode.st_size
        require(total <= MAX_TREE, "PROTECTED_FILES_TOO_LARGE")
        protected[key] = [*metadata, sha(path.read_bytes())]
    return sha(canonical(protected))


def snapshot_databases(root, expectation):
    result = {}
    queries = {
        "lifecycle.sqlite3": ("SELECT * FROM identity ORDER BY id",),
        "commands.sqlite3": ("SELECT * FROM commands ORDER BY id",),
        "data-runtime/tasks.sqlite": ("SELECT * FROM tasks ORDER BY id",),
    }
    for relative, reads in queries.items():
        path = root / relative
        trusted(path)
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            if relative == "lifecycle.sqlite3":
                row = db.execute("SELECT data FROM identity WHERE id=1").fetchone()
                require(row is not None, "MISSING_IDENTITY_STATE")
                identity = json.loads(row[0])
                require(
                    identity["identity"] == expectation["identity"]
                    and identity["activeHash"] == expectation["tokenHash"]
                    and not identity["revoked"]
                    and identity["generation"] == expectation["credentialGeneration"]
                    and identity["configGeneration"] == expectation["configGeneration"],
                    "IDENTITY_GENERATION_MISMATCH",
                )
            else:
                table = "commands" if relative == "commands.sqlite3" else "tasks"
                pending = db.execute(
                    "SELECT 1 FROM "
                    + table
                    + " WHERE status IN ('queued','running') LIMIT 1"
                ).fetchone()
                require(pending is None, "NATIVE_WORK_ACTIVE")
            if (
                relative == "commands.sqlite3"
                and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='projects'"
                ).fetchone()
            ):
                require(
                    db.execute("SELECT 1 FROM projects LIMIT 1").fetchone() is None,
                    "LEGACY_PROJECTS_REQUIRE_MIGRATION",
                )
                reads = (*reads, "SELECT * FROM projects ORDER BY id")
            digest = hashlib.sha256()
            total = 0
            for query in reads:
                for row in db.execute(query):
                    content = repr(row).encode()
                    total += len(content)
                    require(total <= MAX_STATE_PROOF, "STATE_PROOF_TOO_LARGE")
                    digest.update(content + b"\n")
            result[relative] = digest.hexdigest()
    fences = (root / "data-runtime" / "instances").glob("*/fence")
    result["fences"] = snapshot_files(fences)
    return result


def firewall_snapshot():
    # A broken, inaccessible or failing nft is never evidence of its absence.
    for directory in COMMAND_PATH.split(":"):
        try:
            (Path(directory) / "nft").lstat()
        except FileNotFoundError:
            continue
        return json.loads(run(["nft", "-s", "-j", "list", "ruleset"]))

    # Capture both native families on older hosts. Keep the backend identity
    # in the snapshot, so the appearance of nft during promotion is drift.
    proof = {"nftAbsent": True}
    for executable in ("iptables-save", "ip6tables-save"):
        lines = []
        for line in run([executable]).splitlines():
            if line.startswith((b"# Generated by ", b"# Completed on ")):
                continue
            if line.startswith(b":"):
                line = re.sub(rb"\[[0-9]+:[0-9]+\]$", b"[0:0]", line)
            lines.append(line)
        proof[executable] = sha(b"\n".join(lines))
    return proof


class InstalledAgent:
    install = Path("/opt/platform-agent")
    state = Path("/var/lib/platform-agent")
    config = Path("/etc/platform-agent")
    unit_path = Path("/etc/systemd/system/platform-agent.service")

    @property
    def source(self):
        return self.install / "agent"

    @property
    def python(self):
        return self.install / "venv/bin/python"

    def unit(self):
        fields = properties(UNIT, SERVICE_FIELDS)
        path = str(self.source / "main.py")
        require(
            fields["Id"] == UNIT
            and fields["FragmentPath"] == str(self.unit_path)
            and fields["EnvironmentFiles"]
            == str(self.config / "agent.env") + " (ignore_errors=no)"
            and fields["KillMode"] == "control-group"
            and fields["User"] in ("", "root")
            and fields["DynamicUser"] == "no"
            and fields["NeedDaemonReload"] == "no"
            and f"path={self.python} ; argv[]={self.python} {path} ; "
            in fields["ExecStart"]
            and fields["ExecStart"].count("argv[]=") == 1
            and fields["Type"] in ("simple", "exec"),
            "UNSUPPORTED_AGENT_UNIT",
        )
        for field in (
            "ExecCondition",
            "ExecStartPre",
            "ExecStartPost",
            "ExecStop",
            "ExecStopPost",
            "RootDirectory",
            "RootImage",
            "PartOf",
            "ConsistsOf",
            "PropagatesStopTo",
            "RuntimeDirectory",
            "StateDirectory",
            "CacheDirectory",
            "LogsDirectory",
            "ConfigurationDirectory",
            "BindsTo",
            "TriggeredBy",
            "OnFailure",
            "OnSuccess",
        ):
            require(not fields[field], "UNSUPPORTED_AGENT_UNIT")
        for field in (
            "FailureAction",
            "SuccessAction",
            "StartLimitAction",
            "JobTimeoutAction",
        ):
            require(fields[field] == "none", "UNSUPPORTED_AGENT_UNIT")
        # systemd includes the preceding process PID, exit code and timestamps
        # in ExecStart. Only the executable and its approved argv are static.
        fields["ExecStart"] = [str(self.python), path]
        return fields

    def phase(self):
        fields = properties(UNIT, RUNTIME_FIELDS)
        return fields["ActiveState"], int(fields["MainPID"]), fields["InvocationID"]

    def start_limit_hit(self):
        return properties(UNIT, ("Result",))["Result"] == "start-limit-hit"

    def process(self, phase):
        active, pid, invocation = phase
        require(
            active == "active" and pid > 0 and bool(invocation),
            "AGENT_PROCESS_NOT_READY",
        )
        process = Path("/proc") / str(pid)
        require(
            process.stat().st_uid == 0
            and (process / "exe").resolve() == self.python.resolve()
            and (process / "cmdline").read_bytes().split(b"\0")[:-1]
            == [os.fsencode(self.python), os.fsencode(self.source / "main.py")],
            "AGENT_PROCESS_DRIFT",
        )
        env = dict(
            apart.split(b"=", 1)
            for apart in (process / "environ").read_bytes().split(b"\0")
            if b"=" in apart
        )
        require(
            env.get(b"PLATFORM_AGENT_STATE_DIR") == os.fsencode(self.state)
            and env.get(b"PLATFORM_AGENT_PORT") == b"1111"
            and env.get(b"PLATFORM_AGENT_HOST")
            and env.get(b"PLATFORM_AGENT_TOKEN"),
            "AGENT_ENV_DRIFT",
        )
        declared = self.declared_environment()
        require(
            all(env.get(name) == value for name, value in declared.items()),
            "AGENT_ENV_DRIFT",
        )
        address = str(ipaddress.IPv4Address(env[b"PLATFORM_AGENT_HOST"].decode()))
        config = {
            name.decode(): sha(value)
            for name, value in env.items()
            if name.startswith(b"PLATFORM_AGENT_")
        }
        return address, env[b"PLATFORM_AGENT_TOKEN"].decode(), config

    def declared_environment(self):
        env_file = self.config / "agent.env"
        env_mode = trusted(env_file, private=True)
        require(env_mode.st_size <= 65536, "AGENT_ENV_DRIFT")
        declared = {}
        for line in env_file.read_bytes().splitlines():
            name, sep, value = line.partition(b"=")
            require(
                sep and name.startswith(b"PLATFORM_AGENT_") and name not in declared,
                "AGENT_ENV_DRIFT",
            )
            declared[name] = value
        return declared

    def recovery_credential(self, evidence, expectation):
        declared = self.declared_environment()
        token = declared.get(b"PLATFORM_AGENT_TOKEN", b"")
        address = declared.get(b"PLATFORM_AGENT_HOST", b"")
        require(
            sha(token) == expectation["tokenHash"]
            and address.decode() == evidence["address"]
            and all(
                evidence["environment"].get(name.decode()) == sha(value)
                for name, value in declared.items()
            ),
            "RECOVERY_ENV_DRIFT",
        )
        return token.decode()

    def attest(self, address, token):
        connection = http.client.HTTPConnection(address, 1111, timeout=2)
        try:
            results = []
            for path in ("/v1/identity", "/v1/data/capabilities"):
                connection.request(
                    "GET", path, headers={"Authorization": "Bearer " + token}
                )
                response = connection.getresponse()
                content = response.read(65537)
                require(
                    response.status == 200 and len(content) <= 65536,
                    "AGENT_AUTHENTICATION_FAILED",
                )
                results.append(json.loads(content))
            return results
        finally:
            connection.close()

    def protected(self, fields):
        paths = [
            self.config / name
            for name in (
                "host-config.json",
                "agent.env",
                "bootstrap.json",
                "dnsmasq.conf",
                "ingress/nginx.conf",
            )
        ]
        paths += [
            self.state / name
            for name in (
                "host-config.json",
                "bootstrap-result.json",
                "configuration/desired.json",
                "configuration/status.json",
            )
        ]
        paths += [
            self.unit_path,
            *map(Path, fields["DropInPaths"].split()),
            self.python,
            self.install / "venv/pyvenv.cfg",
            Path("/etc/resolv.conf"),
            Path("/etc/nftables.conf"),
            Path("/etc/iptables/rules.v4"),
            Path("/etc/iptables/rules.v6"),
            Path("/etc/systemd/resolved.conf.d/90-platform-upstream.conf"),
            Path("/etc/systemd/system/wg-quick@wg-platform.service.d/dns.conf"),
            Path("/etc/systemd/system/platform-agent-firewall.service"),
            Path("/etc/systemd/system/platform-dns.service"),
            Path("/etc/sysctl.d/91-platform-mesh.conf"),
            Path("/usr/local/lib/platform-agent/firewall.sh"),
        ]
        paths += list(Path("/etc/wireguard").glob("*.conf"))
        paths += list(
            Path("/etc/systemd/system/platform-agent.service.d").glob("*.conf")
        )
        return snapshot_files(paths)

    def network(self):
        # These commands only read native configuration. No keys or rules are returned.
        interfaces = run(["wg", "show", "interfaces"]).decode().split()
        wireguard = {
            name: sha(run(["wg", "showconf", name])) for name in sorted(interfaces)
        }
        routes = json.loads(run(["ip", "-j", "route", "show", "table", "all"]))
        for route in routes:
            route.pop("expires", None)
        rules = json.loads(run(["ip", "-j", "rule", "show"]))
        firewall = firewall_snapshot()
        return sha(
            canonical(
                [wireguard, sorted(map(canonical_string, routes)), rules, firewall]
            )
        )

    def no_pending_restart(self):
        timers = run(
            [
                "systemctl",
                "list-units",
                "--type=timer,service",
                "--state=activating,active",
                "--no-legend",
                "--plain",
                "platform-agent-restart-*",
                "platform-agent-detach-*",
            ]
        )
        require(not timers.strip(), "LIFECYCLE_SUPERVISOR_ACTIVE")
        jobs = (
            run(["systemctl", "list-jobs", "--no-legend", "--plain"])
            .decode()
            .splitlines()
        )
        require(
            not any(UNIT in line.split() for line in jobs), "AGENT_SYSTEMD_JOB_ACTIVE"
        )

    def snapshot(self, expectation):
        fields = self.unit()
        return [
            fields,
            self.protected(fields),
            self.network(),
            snapshot_databases(self.state, expectation),
        ]

    def bound_host(self, expectation):
        status = read_private(self.state / "configuration/status.json")
        desired = read_private(self.state / "configuration/desired.json")
        require(
            status["hostId"] == desired["hostId"] == expectation["hostId"]
            and status["phase"] == "applied"
            and status["digest"] == sha(canonical(desired))
            and status["appliedGeneration"]
            == desired["generation"]
            == expectation["configGeneration"],
            "HOST_CONFIGURATION_MISMATCH",
        )

    def preflight(self, candidate, version):
        # Isolated import of the candidate using the existing interpreter/site-packages.
        program = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "import uvicorn, websockets, psutil; "
            "from agent.src.app import create_app; "
            "from agent.src.tasks.runtime import DataRuntime; "
            "from agent.src.modules.identity import VERSION; "
            "sys.exit(0 if VERSION == sys.argv[2] else 1)"
        )
        try:
            run(
                [
                    str(self.python),
                    "-I",
                    "-B",
                    "-c",
                    program,
                    str(candidate.parent),
                    version,
                ],
                seconds=20,
                output=False,
            )
        except Refusal as exc:
            raise Refusal("CANDIDATE_IMPORT_FAILED") from exc

    def control(self, action):
        require(action in ("start", "stop"), "INVALID_SERVICE_ACTION")
        run(
            ["systemctl", "--job-mode=ignore-dependencies", action, UNIT],
            seconds=45,
            output=False,
        )


def canonical_string(value):
    return canonical(value).decode()


@contextmanager
def lock(path, *, wait_seconds=0):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        actual = trusted(path, private=True)
        opened = os.fstat(fd)
        require(
            (actual.st_dev, actual.st_ino) == (opened.st_dev, opened.st_ino),
            "LOCK_PATH_DRIFT",
        )
        deadline = time.monotonic() + wait_seconds if wait_seconds else None
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if deadline is None or time.monotonic() >= deadline:
                    raise Refusal("HOST_WRITERS_ACTIVE") from exc
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def same_identity(identity, expected):
    return (
        isinstance(identity, dict)
        and isinstance(expected, dict)
        and identity.get("status") == "ready"
        and all(
            expected.get(field) is not None
            and type(identity.get(field)) is type(expected[field])
            and identity.get(field) == expected[field]
            for field in ("identity", "credentialGeneration", "configGeneration")
        )
    )


def has_capabilities(value, *required):
    if (
        not isinstance(value, dict)
        or type(value.get("version")) is not int
        or value["version"] != 1
    ):
        return False
    available = value.get("features")
    return isinstance(available, list) and all(item in available for item in required)


def wait_ready(
    host, expectation, address, credential, previous, version, environment, *, candidate
):
    deadline = time.monotonic() + 30
    capabilities_required = (
        (GATE_FEATURE, REGISTRY_FEATURE) if candidate else (GATE_FEATURE,)
    )
    while time.monotonic() < deadline:
        try:
            phase = host.phase()
            if phase != previous:
                local_address, local_token, local_environment = host.process(phase)
                require(
                    (local_address, local_token, local_environment)
                    == (address, credential, environment),
                    "AGENT_ENV_DRIFT",
                )
                identity, capabilities = host.attest(address, credential)
                require(
                    same_identity(identity, expectation)
                    and isinstance(identity.get("bootId"), str)
                    and identity["bootId"]
                    and identity["bootId"] != expectation["bootId"]
                    and identity.get("version") == version
                    and has_capabilities(capabilities, *capabilities_required),
                    "CANDIDATE_ATTESTATION_FAILED",
                )
                return phase, identity
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            Refusal,
            http.client.HTTPException,
        ):
            pass
        time.sleep(0.5)
    raise Refusal("AGENT_READINESS_TIMEOUT")


def owned_intent(directory, evidence):
    return {"operation": directory.name, "evidenceSha256": sha(canonical(evidence))}


def has_pending_intent(host):
    path = host.state / PENDING_NAME
    return path.exists() or path.is_symlink()


def clear_intent(host, directory, evidence):
    if has_pending_intent(host):
        path = host.state / PENDING_NAME
        require(
            read_private(path) == owned_intent(directory, evidence),
            "RECOVERY_INTENT_DRIFT",
        )
        path.unlink()
        sync_directory(path.parent)


def settle_unit(host):
    deadline = time.monotonic() + 50
    while True:
        try:
            host.no_pending_restart()
        except Refusal as exc:
            if str(exc) != "AGENT_SYSTEMD_JOB_ACTIVE":
                raise
        else:
            phase = host.phase()
            if phase[0] not in ("activating", "deactivating", "reloading"):
                return phase
        require(time.monotonic() < deadline, "ROLLBACK_SYSTEMD_JOB_UNCONFIRMED")
        time.sleep(0.5)


def restart_restored(host, verify):
    deadline = None
    while True:
        verify()
        try:
            host.control("start")
            return
        except Refusal:
            if not host.start_limit_hit():
                raise
            if deadline is None:
                deadline = time.monotonic() + 30
            require(time.monotonic() < deadline, "ROLLBACK_START_LIMIT_UNCONFIRMED")
        # A failed candidate can temporarily exhaust the existing unit rate
        # limit. Wait for it to clear without changing the unit or its counters.
        time.sleep(2)


def finalize_terminal(host, directory, request, evidence, record):
    """Re-attest the exact completed runtime before permitting native writers."""
    marker = host.state / PENDING_NAME
    require(
        has_pending_intent(host)
        and read_private(marker) == owned_intent(directory, evidence),
        "RECOVERY_INTENT_DRIFT",
    )
    status = record["status"]
    original, candidate = evidence["original"], evidence["candidate"]
    live, spare = (
        (candidate, original) if status == "succeeded" else (original, candidate)
    )
    if status == "refused":
        expected_phase = evidence["previous"]
        expected_boot = request["bootId"]
    else:
        expected_phase = record["terminalPhase"]
        expected_boot = record["installed"]["bootId"]
    version = (
        request["version"] if status == "succeeded" else request["previousVersion"]
    )
    capabilities = (
        (GATE_FEATURE, REGISTRY_FEATURE) if status == "succeeded" else (GATE_FEATURE,)
    )
    phase = settle_unit(host)
    require(phase == tuple(expected_phase), "RECOVERY_FINAL_RUNTIME_DRIFT")
    credential = host.recovery_credential(evidence, request)
    address, environment = evidence["address"], evidence["environment"]
    require(
        host.process(phase) == (address, credential, environment),
        "RECOVERY_FINAL_ENV_DRIFT",
    )
    identity, available = host.attest(address, credential)
    require(
        same_identity(identity, request)
        and identity.get("bootId") == expected_boot
        and identity.get("version") == version
        and has_capabilities(available, *capabilities),
        "RECOVERY_FINAL_ATTESTATION_DRIFT",
    )
    require(
        live == source_tree(host.source)
        and spare == source_tree(directory / "agent")
        and evidence["protected"] == host.snapshot(request),
        "RECOVERY_FINAL_STATE_DRIFT",
    )
    require(phase == host.phase(), "RECOVERY_FINAL_RUNTIME_DRIFT")
    clear_intent(host, directory, evidence)


def restore(
    host,
    directory,
    request,
    evidence,
    candidate_phase,
    mark,
    failure,
    *,
    restoring=False,
):
    """Compare exact owned source, runtime and protected state before any recovery mutation."""
    candidate = directory / "agent"
    original, staged, protected = (
        evidence[key] for key in ("original", "candidate", "protected")
    )
    previous = tuple(evidence["previous"])
    phase = settle_unit(host)
    live, spare = source_tree(host.source), source_tree(candidate)
    require(protected == host.snapshot(request), "ROLLBACK_PROTECTED_STATE_DRIFT")
    if live == original and spare == staged and phase == previous:
        details = {
            "error": str(failure)
            if isinstance(failure, Refusal)
            else "HOST_CHECK_FAILED"
        }
        mark("refused", **details)
        return {"status": "refused", **details}

    marker = host.state / PENDING_NAME
    require(
        has_pending_intent(host)
        and read_private(marker) == owned_intent(directory, evidence),
        "RECOVERY_INTENT_DRIFT",
    )
    credential = host.recovery_credential(evidence, request)
    address, environment = evidence["address"], evidence["environment"]
    if live == staged and spare == original:
        if phase[0] == "active":
            require(
                candidate_phase is not None and phase == tuple(candidate_phase),
                "ROLLBACK_RUNTIME_DRIFT",
            )
            require(
                host.process(phase) == (address, credential, environment),
                "ROLLBACK_RUNTIME_DRIFT",
            )
            require(phase == host.phase(), "ROLLBACK_RUNTIME_DRIFT")
            host.control("stop")
        require(
            host.phase()[0] in ("inactive", "failed") and host.phase()[1] == 0,
            "ROLLBACK_STOP_UNCONFIRMED",
        )
        require(
            protected == host.snapshot(request)
            and source_tree(host.source) == staged
            and source_tree(candidate) == original,
            "ROLLBACK_SOURCE_DRIFT",
        )
        exchange(host.source, candidate)
    else:
        require(live == original and spare == staged, "ROLLBACK_SOURCE_DRIFT")

    phase = host.phase()
    require(protected == host.snapshot(request), "ROLLBACK_PROTECTED_STATE_DRIFT")
    if phase[0] in ("inactive", "failed") and phase[1] == 0:
        mark("restoring")

        def verify():
            settled = settle_unit(host)
            require(
                settled[0] in ("inactive", "failed") and settled[1] == 0,
                "ROLLBACK_RUNTIME_DRIFT",
            )
            require(
                original == source_tree(host.source)
                and staged == source_tree(candidate)
                and protected == host.snapshot(request)
                and settled == host.phase(),
                "ROLLBACK_SOURCE_DRIFT",
            )

        restart_restored(host, verify)
    else:
        # A previous recovery may have restarted the original before dying.
        # Verify that result without stopping or starting a possibly foreign service.
        require(restoring and phase[0] == "active", "ROLLBACK_RUNTIME_DRIFT")
    observed, restored = wait_ready(
        host,
        request,
        address,
        credential,
        previous,
        request["previousVersion"],
        environment,
        candidate=False,
    )
    require(
        original == source_tree(host.source)
        and protected == host.snapshot(request)
        and observed == host.phase(),
        "ROLLBACK_ATTESTATION_FAILED",
    )
    details = {"installed": restored, "terminalPhase": list(observed)}
    mark("rolled_back", **details)
    return {"status": "rolled_back", **details}


def promote(host, directory, request, mark):
    archive_path = directory / "archive.tgz"
    require(
        trusted(archive_path, private=True).st_size <= MAX_ARCHIVE, "ARCHIVE_TOO_LARGE"
    )
    archive = archive_path.read_bytes()
    require(sha(archive) == request["sourceSha256"], "ARCHIVE_HASH_MISMATCH")
    previous = host.phase()
    address, credential, environment = host.process(previous)
    require(
        sha(credential.encode()) == request["tokenHash"],
        "ACTIVE_ENV_CREDENTIAL_MISMATCH",
    )
    identity, capabilities = host.attest(address, credential)
    require(
        same_identity(identity, request)
        and identity.get("bootId") == request["bootId"]
        and identity.get("version") == request["previousVersion"]
        and has_capabilities(capabilities, GATE_FEATURE),
        "OLD_AGENT_WRITER_GATE_UNAVAILABLE",
    )
    host.bound_host(request)
    original = source_tree(host.source)
    protected = host.snapshot(request)
    candidate = directory / "agent"
    extract_agent(archive, candidate)
    staged = source_tree(candidate)
    require(original[0] == staged[0], "SOURCE_ON_DIFFERENT_FILESYSTEM")
    host.preflight(candidate, request["version"])
    # Prove exchange support on this filesystem while the agent is still running.
    left, right = directory / "exchange-check-a", directory / "exchange-check-b"
    left.mkdir()
    right.mkdir()
    exchange(left, right)
    left.rmdir()
    right.rmdir()
    mark("staged", original=original, candidate=staged)
    with lock(host.state / GATE):
        require(not has_pending_intent(host), "PRIOR_SOFTWARE_OUTCOME_UNKNOWN")
        host.no_pending_restart()
        require(
            previous == host.phase()
            and original == source_tree(host.source)
            and staged == source_tree(candidate)
            and protected == host.snapshot(request),
            "PRE_SWITCH_COMPARE_FAILED",
        )
        evidence = {
            "requestSha256": sha(canonical(request)),
            "original": original,
            "candidate": staged,
            "previous": list(previous),
            "protected": protected,
            "address": address,
            "environment": environment,
        }
        durable_json(directory / "recovery.json", evidence)
        mark("stopping")
        durable_json(host.state / PENDING_NAME, owned_intent(directory, evidence))
        attempted_candidate = None
        try:
            host.control("stop")
            require(
                host.phase()[0] == "inactive" and host.phase()[1] == 0,
                "AGENT_STOP_UNCONFIRMED",
            )
            require(
                protected == host.snapshot(request)
                and original == source_tree(host.source)
                and staged == source_tree(candidate),
                "STOPPED_COMPARE_FAILED",
            )
            exchange(host.source, candidate)
            mark("promoted")
            try:
                host.control("start")
            finally:
                attempted_candidate = host.phase()
                mark("starting", candidatePhase=list(attempted_candidate))
            observed, installed = wait_ready(
                host,
                request,
                address,
                credential,
                previous,
                request["version"],
                environment,
                candidate=True,
            )
            require(observed == attempted_candidate, "CANDIDATE_RUNTIME_DRIFT")
            require(
                protected == host.snapshot(request)
                and staged == source_tree(host.source)
                and original == source_tree(candidate)
                and attempted_candidate == host.phase(),
                "POST_SWITCH_COMPARE_FAILED",
            )
            details = {"installed": installed, "terminalPhase": list(observed)}
            mark("succeeded", **details)
            terminal = {"status": "succeeded", **details}
        except Exception as failure:
            terminal = restore(
                host, directory, request, evidence, attempted_candidate, mark, failure
            )
        finalize_terminal(host, directory, request, evidence, terminal)


def work_directory(host, operation, *, create=False):
    require(bool(SAFE_ID.fullmatch(operation)), "INVALID_OPERATION_ID")
    trusted(host.install, directory=True)
    root = host.install / ".software-upgrades"
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
        sync_directory(host.install)
    elif not root.exists() and not root.is_symlink():
        return None
    trusted(root, directory=True, private=True)
    return root / operation


def receipt(directory):
    if directory is None or not directory.exists() and not directory.is_symlink():
        return None
    trusted(directory, directory=True, private=True)
    path = directory / "receipt.json"
    if path.exists() or path.is_symlink():
        return read_private(path)
    return {"jobId": directory.name, "status": "incomplete_submission"}


def submit(host, operation, payload):
    fields = (
        "hostId",
        "version",
        "previousVersion",
        "sourceSha256",
        "identity",
        "bootId",
        "tokenHash",
        "credentialGeneration",
        "configGeneration",
    )
    expectation = {key: payload[key] for key in fields}
    require(bool(SAFE_ID.fullmatch(expectation["hostId"])), "INVALID_HOST_ID")
    require(bool(SHA.fullmatch(expectation["tokenHash"])), "INVALID_CREDENTIAL_HASH")
    require(bool(SHA.fullmatch(expectation["sourceSha256"])), "INVALID_SOURCE_HASH")
    archive = base64.b64decode(payload["archive"], validate=True)
    program = payload["program"].encode()
    require(len(program) <= 128 * 1024, "INVALID_SUPERVISOR_SOURCE")
    require(
        len(archive) <= MAX_ARCHIVE and sha(archive) == expectation["sourceSha256"],
        "ARCHIVE_HASH_MISMATCH",
    )
    directory = work_directory(host, operation, create=True)
    with lock(directory.parent / "submission.lock"):
        old = receipt(directory)
        if old is not None:
            return old
        require(not has_pending_intent(host), "PRIOR_SOFTWARE_OUTCOME_UNKNOWN")
        for prior in directory.parent.iterdir():
            if prior.is_dir() or prior.is_symlink():
                pending = receipt(prior)
                require(
                    pending["status"] in ("succeeded", "refused", "rolled_back"),
                    "PRIOR_SOFTWARE_OUTCOME_UNKNOWN",
                )
        # A half-created request directory also prevents an ambiguous replay.
        directory.mkdir(mode=0o700)
        sync_directory(directory.parent)
        write_private(directory / "archive.tgz", archive)
        write_private(directory / "supervisor.py", program)
        durable_json(directory / "request.json", expectation)
        durable_json(
            directory / "receipt.json",
            {
                "jobId": operation,
                "hostId": expectation["hostId"],
                "version": expectation["version"],
                "sourceSha256": expectation["sourceSha256"],
                "status": "submitted",
            },
        )
        try:
            # A separate systemd-managed cleanup process runs after abnormal
            # main-process exit, including RuntimeMaxSec termination.
            post_stop = (
                f"{sys.executable} -I {directory / 'supervisor.py'} recover {operation}"
            )
            run(
                [
                    "systemd-run",
                    "--quiet",
                    "--collect",
                    "--unit=platform-agent-software-" + operation,
                    "--property=Type=exec",
                    f"--property=RuntimeMaxSec={SUPERVISOR_TIMEOUT}",
                    f"--property=TimeoutStopSec={RECOVERY_TIMEOUT}",
                    "--property=UMask=0077",
                    "--property=ExecStopPost=" + post_stop,
                    sys.executable,
                    "-I",
                    str(directory / "supervisor.py"),
                    "apply",
                    operation,
                ],
                seconds=15,
                output=False,
            )
        except Refusal:
            # systemd may have accepted the job before the reply was lost.
            pass
        return receipt(directory)


def apply(host, operation):
    directory = work_directory(host, operation)
    require(directory is not None, "UNKNOWN_OPERATION")
    record = receipt(directory)
    require(
        record is not None and record["status"] == "submitted",
        "OPERATION_ALREADY_ATTEMPTED",
    )
    expectation = read_private(directory / "request.json")
    trusted(directory / "archive.tgz", private=True)

    def mark(status, **details):
        record.update(details, status=status)
        durable_json(directory / "receipt.json", record)

    try:
        # Distinct from the short admission lock, this guards staging and service
        # changes against all other software-upgrade supervisors on the host.
        with lock(directory.parent / "promotion.lock"):
            require(
                receipt(directory)["status"] == "submitted",
                "OPERATION_ALREADY_ATTEMPTED",
            )
            mark("validating")
            promote(host, directory, expectation, mark)
    except Exception as exc:
        # A recorded final outcome with a still-armed gate is finalized by
        # ExecStopPost, which compares the same evidence before clearing it.
        if record["status"] not in TERMINAL_PHASES:
            mark(
                "needs_attention" if record["status"] in RECOVERY_PHASES else "refused",
                error=str(exc) if isinstance(exc, Refusal) else "HOST_CHECK_FAILED",
            )
    return record


def recover(host, operation):
    directory = work_directory(host, operation)
    record = receipt(directory)
    require(record is not None, "UNKNOWN_OPERATION")
    with lock(directory.parent / "promotion.lock", wait_seconds=5):
        record = receipt(directory)

        def mark(status, **details):
            record.update(details, status=status)
            durable_json(directory / "receipt.json", record)

        status = record["status"]
        if (
            status == "needs_attention"
            or status in TERMINAL_PHASES
            and not has_pending_intent(host)
        ):
            return record
        if status not in RECOVERY_PHASES | TERMINAL_PHASES:
            require(not has_pending_intent(host), "RECOVERY_INTENT_DRIFT")
            mark("refused", error="SUPERVISOR_EXITED_BEFORE_STOP")
            return record
        try:
            with lock(host.state / GATE, wait_seconds=5):
                request = read_private(directory / "request.json")
                evidence = read_private(directory / "recovery.json")
                require(
                    evidence["requestSha256"] == sha(canonical(request)),
                    "RECOVERY_REQUEST_DRIFT",
                )
                if status not in TERMINAL_PHASES:
                    restore(
                        host,
                        directory,
                        request,
                        evidence,
                        record.get("candidatePhase"),
                        mark,
                        Refusal("SOFTWARE_SUPERVISOR_INTERRUPTED"),
                        restoring=status == "restoring",
                    )
                if has_pending_intent(host):
                    finalize_terminal(host, directory, request, evidence, record)
        except Exception as exc:
            mark(
                "needs_attention",
                error=str(exc)
                if isinstance(exc, Refusal)
                else "HOST_RECOVERY_CHECK_FAILED",
            )
    return record


def cli():
    os.umask(0o077)
    try:
        require(os.geteuid() == 0 and sys.platform == "linux", "LINUX_ROOT_REQUIRED")
        action, operation = sys.argv[1:]
        host = InstalledAgent()
        if action == "apply":
            apply(host, operation)
            return
        if action == "recover":
            recover(host, operation)
            return
        if action == "submit":
            payload = sys.stdin.buffer.read(MAX_MESSAGE + 1)
            require(len(payload) <= MAX_MESSAGE, "SUBMISSION_TOO_LARGE")
            value = submit(host, operation, json.loads(payload))
        elif action == "status":
            value = receipt(work_directory(host, operation))
            if value and value.get("status") == "succeeded":
                value["sourceMatches"] = (
                    not has_pending_intent(host)
                    and source_tree(host.source) == value["candidate"]
                )
        else:
            raise Refusal("UNKNOWN_SUPERVISOR_ACTION")
        print(canonical(value).decode())
    except (OSError, ValueError, KeyError, TypeError, Refusal, sqlite3.Error):
        # The controller may safely retry observing this exact receipt. No host
        # exception, command output, source content or credential is sent back.
        raise SystemExit(1) from None


if __name__ == "__main__":
    cli()
