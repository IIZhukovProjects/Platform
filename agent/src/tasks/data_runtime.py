"""Durable data tasks in the existing agent: fenced bundles, snapshots, artifacts."""

from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from opentelemetry.trace import SpanKind
from ..infrastructure.tracing import span, trace_call
from ..infrastructure.software_gate import CAPABILITY as SOFTWARE_UPGRADE_GATE
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, SecretStr

SAFE = re.compile(r"^[a-zA-Z0-9_-]{1,90}$")


def safe(value):
    if not SAFE.fullmatch(value):
        raise ValueError("Invalid data identity")
    return value


class DataTask(BaseModel):
    taskId: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,90}$")
    instanceId: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,90}$")
    fence: int = Field(ge=1)
    action: str = Field(
        pattern=r"^(apply|inspect|stop|start|garage|snapshot|restore|remove-snapshot|postgres-sanitize|destroy|journal-status|snapshot-journal|restore-journal|snapshot-history|restore-history|public-proxy|public-certificate|delivery-start|delivery-stop|delivery-restore|delivery-command|delivery-gateway|delivery-repair|internet-wg|internet-control|internet-transport|internet-relay|internet-wg-forward|internet-wg-sessions)$"
    )
    payload: SecretStr


class DataRuntime:
    def __init__(self, settings):
        self.settings = settings
        self.root = settings.state_dir / "data-runtime"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = self.root / "tasks.sqlite"
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.internet_pool = ThreadPoolExecutor(max_workers=1)
        self.inspection_pool = ThreadPoolExecutor(max_workers=2)
        with self.connect() as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,digest TEXT,status TEXT,result TEXT)"
            )
            c.execute(
                "UPDATE tasks SET status='outcome-unknown' WHERE status IN ('running','queued')"
            )

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.db, timeout=30)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def readonly_inspection(request):
        # Only fixed typed inspection commands use this lane. Network mutations
        # retain the single writer; instance/root ownership locks still apply.
        if request.action not in ("internet-transport", "internet-relay"):
            return False
        try:
            body = json.loads(request.payload.get_secret_value())
        except (ValueError, TypeError):
            return False
        return (isinstance(body, dict) and set(body) == {"operation", "grant"}
                and body["operation"] == "inspect" and isinstance(body["grant"], dict))

    def submit(self, request):
        canonical = (
            json.dumps(request.model_dump(exclude={"payload"}), sort_keys=True)
            + request.payload.get_secret_value()
        )
        digest = hmac.new(
            self.settings.token.encode(), canonical.encode(), hashlib.sha256
        ).hexdigest()
        with self.lock, self.connect() as c:
            old = c.execute(
                "SELECT digest FROM tasks WHERE id=?", (request.taskId,)
            ).fetchone()
            if old:
                if old[0] != digest:
                    raise HTTPException(409, "Task ID belongs to another payload")
            else:
                c.execute(
                    "INSERT INTO tasks VALUES(?,?,?,?)",
                    (request.taskId, digest, "queued", "{}"),
                )
                c.commit()
                pool = self.internet_pool if request.action in ("internet-wg","internet-control","internet-transport","internet-relay","internet-wg-forward","internet-wg-sessions") else self.pool
                if self.readonly_inspection(request):
                    pool = self.inspection_pool
                pool.submit(copy_context().run, self.execute, request)
        return self.status(request.taskId)

    def status(self, id):
        with self.connect() as c:
            row = c.execute(
                "SELECT status,result FROM tasks WHERE id=?", (safe(id),)
            ).fetchone()
        if not row:
            raise HTTPException(404, "Data task not found")
        return {"taskId": id, "status": row[0], "result": json.loads(row[1])}

    def wait(self, id, seconds):
        if not 0 <= seconds <= 5:
            raise ValueError("Task response wait must be bounded")
        deadline = time.monotonic() + seconds
        while True:
            result = self.status(id)
            if result["status"] not in ("queued", "running") or time.monotonic() >= deadline:
                return result
            time.sleep(min(.05, max(0, deadline - time.monotonic())))

    @contextmanager
    def instance(self, id, fence, *, observe=False):
        root = self.root / "instances" / safe(id)
        if not observe:
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(root / "lock", "rb" if observe else "a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            path = root / "fence"
            current = int(path.read_text()) if path.exists() else 0
            if fence < current:
                raise ValueError("Stale operation fence")
            if not observe:
                self.write(path, str(fence))
            yield root

    def write(self, path, content):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    @trace_call("agent subprocess", SpanKind.INTERNAL)
    def run(self, argv, *, input=None, timeout=900):
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.settings.system_environment,
            start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(input=input, timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()
            raise RuntimeError("Data runtime command timed out") from None
        if process.returncode:
            raise RuntimeError("Data runtime command failed")
        return stdout

    def compose(self, root, *args):
        return self.run(
            [
                "docker",
                "compose",
                "--project-name",
                "pd-" + root.name,
                "--file",
                str(root / "compose.json"),
                *args,
            ]
        )

    def execute(self, request):
        with span("agent " + request.action, SpanKind.INTERNAL):
            return self._execute(request)

    def _execute(self, request):
        with self.connect() as c:
            c.execute("UPDATE tasks SET status='running' WHERE id=?", (request.taskId,))
        try:
            payload = json.loads(request.payload.get_secret_value())
            if request.action=="internet-wg-sessions":
                from ..modules.internet import session_fence
                if request.fence!=session_fence(payload):raise ValueError("Session read fence differs from permission")
            if request.action=="internet-control" and request.fence!=payload.get("revision"):
                raise ValueError("Control task fence does not match immutable delivery")
            if request.action=="internet-transport":
                from ..modules.internet import transport_authority
                if request.fence!=transport_authority(payload)['sequence']:
                    raise ValueError("Transport task fence does not match immutable delivery")
            if request.action=="internet-wg-forward":
                from ..modules.internet import forward_fence
                if request.fence!=forward_fence(payload):raise ValueError("WG forward fence differs from immutable permission")
            if request.action=="internet-relay":
                from ..modules.internet import relay_fence
                if request.fence!=relay_fence(payload):
                    raise ValueError("Relay task fence does not match immutable delivery")
            with self.instance(request.instanceId, request.fence, observe=request.action == "journal-status") as root:
                result = self.perform(root, request.action, payload)
            status = "succeeded"
        except Exception as exc:
            result = {"error": "Data runtime task failed; inspect before retry"}
            if request.action == "internet-wg-sessions":
                result["errorCode"] = "INTERNET_WG_SESSIONS_FAILED"
            if request.action == "internet-wg":
                result["errorCode"] = "INTERNET_WG_APPLY_FAILED"
            if request.action == "internet-control":
                result["errorCode"] = "INTERNET_CONTROL_APPLY_FAILED"
            if request.action == "internet-transport":
                result["errorCode"] = "INTERNET_TRANSPORT_ACTION_FAILED"
            if request.action == "internet-wg-forward":
                result["errorCode"] = "INTERNET_WG_FORWARD_FAILED"
            if request.action == "internet-relay":
                result["errorCode"] = "INTERNET_RELAY_ACTION_FAILED"
            if request.action in ("public-proxy", "public-certificate"):
                from ..modules.public_proxy import PublicProxyError
                result["errorCode"] = exc.code if isinstance(exc, PublicProxyError) else "PUBLIC_PROXY_ACME_FAILED" if request.action == "public-certificate" else "PUBLIC_PROXY_APPLY_FAILED"
            status = "failed"
        with self.connect() as c:
            c.execute(
                "UPDATE tasks SET status=?,result=? WHERE id=?",
                (status, json.dumps(result), request.taskId),
            )

    def perform(self, root, action, payload):
        if action=="internet-wg-sessions":
            from ..modules.internet import read_sessions,session_instance
            if root.name!=session_instance(payload):raise ValueError("Session instance differs from assigned node/generation")
            return read_sessions(self,root,payload)
        if action=="internet-wg-forward":
            from ..modules.internet import apply_forward,forward_instance
            if root.name!=forward_instance(payload):raise ValueError("WG forwarding instance differs from node/generation")
            return apply_forward(self,root,payload)
        if action=="internet-relay":
            from ..modules.internet import apply_relay,relay_instance
            if root.name!=relay_instance(payload):raise ValueError("Relay instance is not bound to node/component/generation")
            return apply_relay(self,root,payload)
        if action=="internet-transport":
            from ..modules.internet import apply_transport,transport_instance
            if root.name!=transport_instance(payload):raise ValueError("Transport instance is not bound to node/link/generation")
            return apply_transport(self,root,payload)
        if action=="internet-control":
            from ..modules.internet import apply_control,control_instance
            if root.name!=control_instance(payload):raise ValueError("Control instance is not bound to route/node")
            return apply_control(self,root,payload)
        if action == "internet-wg":
            from ..modules.internet import InternetNode
            if root.name != "internet-node-" + payload.get("nodeId", ""):
                raise ValueError("Internet task instance is not bound to its VPS")
            return InternetNode(self, root).apply(payload)
        if action.startswith("delivery-"):
            from .deployment import DeploymentRuntime

            return DeploymentRuntime(self, root).perform(action, payload)
        if action in ("public-proxy", "public-certificate"):
            from ..modules.public_proxy import PublicProxy
            pool_id = payload.get("poolId", "")
            if not re.fullmatch(r"edge_[a-f0-9]{32}", pool_id):
                raise ValueError("Invalid public proxy pool")
            proxy_root = self.root / "instances" / ("edge-" + pool_id)
            proxy_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            manager = PublicProxy(self, proxy_root)
            with open(proxy_root / "public.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                return manager.apply(payload) if action == "public-proxy" else manager.certificate(payload)

        if action == "apply":
            bundle = payload["files"]
            from .observability_journal import guard_journal_apply
            guard_journal_apply(root, bundle)
            directories = payload.get("directories", [])
            if (
                not isinstance(directories, list)
                or len(directories) > 16
                or any(
                    not isinstance(name, str)
                    or not re.fullmatch(r"volume-[a-z0-9-]{1,40}", name)
                    for name in directories
                )
            ):
                raise ValueError("Invalid runtime volume directory")
            group_writable = payload.get("groupWritableDirectories", [])
            if (
                not isinstance(group_writable, list)
                or len(group_writable) > len(directories)
                or any(
                    not isinstance(name, str) or name not in directories
                    for name in group_writable
                )
            ):
                raise ValueError("Invalid group-writable runtime directory")
            fingerprint = (
                {"files": bundle, "directories": directories} if directories else bundle
            )
            if group_writable:
                fingerprint = {**fingerprint, "groupWritableDirectories": group_writable}
            digest = hmac.new(
                self.settings.token.encode(),
                json.dumps(fingerprint, sort_keys=True).encode(),
                hashlib.sha256,
            ).hexdigest()
            marker = root / "bundle.hash"
            if marker.exists() and marker.read_text() == digest:
                try:
                    state = self.perform(root, "inspect", {})
                    if state["services"] and all(
                        s["state"] == "running" for s in state["services"]
                    ):
                        return {"applied": True, "unchanged": True}
                except Exception:
                    pass
            if 'registry' in payload:
                from ..infrastructure.registry import IMAGE, registry_session
                credentials = payload['registry']
                services = json.loads(bundle['compose.json'])['services']
                images = [service['image'] for service in services.values()
                          if service.get('image', '').startswith(credentials['server'] + '/')]
                if (not images or any(not IMAGE.fullmatch(image) for image in images)
                        or any('build' in service or service.get('pull_policy', 'missing') not in ('missing', 'never')
                               for service in services.values() if service.get('image') in images)):
                    raise ValueError('Private bundle images require immutable cached pulls')
                with registry_session(root, images, credentials) as (docker, _):
                    for image in sorted(set(images)):
                        self.run([*docker, 'pull', image], timeout=900)
            for name, content in bundle.items():
                if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,79}", name):
                    raise ValueError("Unsafe filename")
                self.write(root / name, content.replace("@ROOT@", str(root)))
            for directory in ("data", "snapshots", "etcd", "sentinel", *directories):
                path = root / directory
                path.mkdir(exist_ok=True, mode=0o700)
                if path.is_symlink():
                    raise ValueError("Unsafe data directory")
                os.chown(path, 999, 999)
                os.chmod(path, 0o770 if directory in group_writable else 0o700)
            for name in bundle:
                if name not in ("compose.json", "Dockerfile"):
                    os.chown(root / name, 999, 999)
            if "users.acl" in bundle and not (root / "data" / "users.acl").exists():
                self.write(root / "data" / "users.acl", bundle["users.acl"])
                os.chown(root / "data" / "users.acl", 999, 999)
            if (
                "sentinel.conf" in bundle
                and not (root / "sentinel" / "sentinel.conf").exists()
            ):
                self.write(root / "sentinel" / "sentinel.conf", bundle["sentinel.conf"])
                os.chown(root / "sentinel" / "sentinel.conf", 999, 999)
            self.compose(root, "config", "--quiet")
            self.compose(
                root,
                "up",
                "--detach",
                "--build",
                "--force-recreate",
                "--remove-orphans",
            )
            self.write(root / "bundle.hash", digest)
            return {"applied": True}
        if action == "inspect":
            data = self.compose(root, "ps", "--format", "json").decode()
            # Compose versions emit either one array or JSON lines.
            rows = (
                json.loads(data)
                if data.lstrip().startswith("[")
                else [json.loads(s) for s in data.splitlines() if s.strip()]
            )
            return {
                "services": [
                    {
                        "service": r.get("Service"),
                        "state": r.get("State"),
                        "health": r.get("Health"),
                    }
                    for r in rows
                ]
            }
        if action in ("stop", "start"):
            if action == "stop" and not (root / "compose.json").is_file():
                return {"changed": False, "notInstalled": True}
            self.compose(root, action)
            return {"changed": True}
        if action == "garage":
            if payload["operation"] not in {
                "GetNodeInfo",
                "GetClusterStatus",
                "GetClusterHealth",
                "ConnectClusterNodes",
                "GetClusterLayout",
                "UpdateClusterLayout",
                "ApplyClusterLayout",
                "CreateBucket",
                "ListBuckets",
                "ImportKey",
                "GetKeyInfo",
                "ListKeys",
                "AllowBucketKey",
                "DenyBucketKey",
                "DeleteKey",
            }:
                raise ValueError("Unsupported Garage operation")
            raw = self.run(
                [
                    "docker",
                    "exec",
                    "-i",
                    "pd-" + root.name + "-garage",
                    "/garage",
                    "json-api",
                    payload["operation"],
                    "-",
                ],
                input=json.dumps(payload.get("body", {})).encode(),
            )
            data = json.loads(raw)
            # Generated credentials must be imported from platform, never emitted into receipts.
            for name in ("secretAccessKey", "secretKey", "adminToken"):
                if isinstance(data, dict):
                    data.pop(name, None)
            return data
        if action == "destroy":
            if (root / "compose.json").exists():
                self.compose(root, "down", "--remove-orphans")
            else:
                owned = (
                    self.run(
                        [
                            "docker",
                            "ps",
                            "-aq",
                            "--filter",
                            "label=platform.data.instance=" + root.name,
                        ]
                    )
                    .decode()
                    .split()
                )
                if any(not re.fullmatch(r"[a-f0-9]{12,64}", id) for id in owned):
                    raise ValueError("Invalid owned container identity")
                if owned:
                    self.run(["docker", "rm", "--force", *owned])
            if payload.get("deleteData"):
                for name in ("data", "etcd", "sentinel", "snapshots"):
                    path = root / name
                    if path.is_symlink():
                        raise ValueError("Unsafe data volume")
                    if path.exists():
                        shutil.rmtree(path)
            return {"stopped": True, "dataRetained": not payload.get("deleteData")}
        if action in ("snapshot-history", "restore-history"):
            from .observability_history import restore_history, snapshot_history

            snapshot_id = safe(payload["snapshotId"])
            archive = self.root / "exports" / (snapshot_id + ".tar.gz")
            archive.parent.mkdir(exist_ok=True, mode=0o700)
            if action == "snapshot-history":
                snapshot_history(root, archive, self.compose)
                return self.export_info(archive, snapshot_id)
            return restore_history(
                root, archive, snapshot_id, float(payload["capturedAt"]), self.compose
            )
        if action == "journal-status":
            from .observability_journal import journal_status
            return journal_status(root)
        if action in ("snapshot-journal", "restore-journal"):
            from .observability_journal import restore_journal, snapshot_journal

            snapshot_id = safe(payload["snapshotId"])
            archive = self.root / "exports" / (snapshot_id + ".tar.gz")
            archive.parent.mkdir(exist_ok=True, mode=0o700)
            if action == "snapshot-journal":
                if not archive.exists():
                    limits = snapshot_journal(root, archive)
                else:
                    from .observability_journal import journal_status
                    limits = journal_status(root)["signalLimitsMiB"]
                    if limits:
                        raise ValueError("A partitioned snapshot requires a new snapshot ID")
                result = self.export_info(archive, snapshot_id)
                if limits:
                    result["signalLimitsMiB"] = limits
                return result
            return restore_journal(root, archive)
        if action == "snapshot":
            id = safe(payload["snapshotId"])
            kind = payload["kind"]
            folder = root / "snapshots" / id
            archive = self.root / "exports" / (id + ".tar.gz")
            archive.parent.mkdir(exist_ok=True, mode=0o700)
            if archive.exists():
                return self.export_info(archive, id)
            if folder.exists():
                shutil.rmtree(folder)
            if kind == "postgresql":
                folder.mkdir(parents=True, exist_ok=True)
                self.run(
                    [
                        "docker",
                        "exec",
                        "--user",
                        "0",
                        "pd-" + root.name + "-postgres",
                        "sh",
                        "-c",
                        "mkdir -p /snapshots/"
                        + id
                        + " && chown postgres:postgres /snapshots/"
                        + id,
                    ]
                )
                self.run(
                    [
                        "docker",
                        "exec",
                        "--env",
                        "PGPASSFILE=/config/pgpass",
                        "--user",
                        "postgres",
                        "pd-" + root.name + "-postgres",
                        "pg_basebackup",
                        "-h",
                        payload.get("address", "127.0.0.1"),
                        "-p",
                        str(int(payload.get("port", 5432))),
                        "-U",
                        "postgres",
                        "-D",
                        "/snapshots/" + id,
                        "-Fp",
                        "-X",
                        "stream",
                        "-c",
                        "fast",
                    ],
                    timeout=7200,
                )
            elif kind == "kv":
                folder.mkdir(parents=True, exist_ok=True)
                # admin.conf contains only the env assignment; password never enters argv/receipts.
                self.run(
                    [
                        "docker",
                        "exec",
                        "pd-" + root.name + "-valkey",
                        "sh",
                        "-c",
                        ". /config/admin.env; export REDISCLI_AUTH; valkey-cli -p "
                        + str(int(payload.get("port", 6379)))
                        + " --rdb /snapshots/"
                        + id
                        + "/dump.rdb",
                    ],
                    timeout=7200,
                )
            else:
                raise ValueError("S3 backups use the native object archive driver")
            fd, tmp = tempfile.mkstemp(dir=archive.parent)
            os.close(fd)
            try:
                with tarfile.open(tmp, "w:gz") as tar:
                    tar.add(folder, arcname="data")
                os.chmod(tmp, 0o600)
                os.replace(tmp, archive)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            shutil.rmtree(folder)
            return self.export_info(archive, id)
        if action == "remove-snapshot":
            (self.root / "exports" / (safe(payload["snapshotId"]) + ".tar.gz")).unlink(
                missing_ok=True
            )
            return {"removed": True}
        if action == "postgres-sanitize":
            password = payload["password"]
            if not re.fullmatch(r"[a-f0-9]{64}", password):
                raise ValueError("Invalid generated password")
            script = (
                "DO $$ DECLARE r record; BEGIN FOR r IN SELECT rolname FROM pg_roles WHERE rolcanlogin AND rolname <> 'postgres' LOOP EXECUTE format('ALTER ROLE %I NOLOGIN',r.rolname); END LOOP; END $$; ALTER ROLE postgres PASSWORD '"
                + password
                + "';"
            )
            self.run(
                [
                    "docker",
                    "exec",
                    "-i",
                    "--user",
                    "postgres",
                    "pd-" + root.name + "-postgres",
                    "psql",
                    "-U",
                    "postgres",
                    "-v",
                    "ON_ERROR_STOP=1",
                ],
                input=script.encode(),
            )
            return {"sanitized": True}
        if action == "restore":
            id = safe(payload["snapshotId"])
            archive = self.root / "exports" / (id + ".tar.gz")
            marker = root / "restore.json"
            digest = self.export_info(archive, id)["sha256"]
            if marker.exists() and json.loads(marker.read_text()) == {
                "snapshotId": id,
                "sha256": digest,
            }:
                return {"restored": True, "unchanged": True}
            target = root / "data"
            if target.is_symlink():
                raise ValueError("Unsafe restore directory")
            if target.exists() and any(target.iterdir()):
                raise ValueError("Restore requires empty new data volume")
            target.mkdir(exist_ok=True)
            with tarfile.open(archive, "r:gz") as tar:
                for member in tar:
                    if (
                        not member.name.startswith("data/")
                        or member.issym()
                        or member.islnk()
                        or member.isdev()
                    ):
                        if member.name == "data":
                            continue
                        raise ValueError("Unsafe archive entry")
                    relative = Path(member.name).relative_to("data")
                    if ".." in relative.parts:
                        raise ValueError("Unsafe archive path")
                    destination = target / relative
                    if member.isdir():
                        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
                    elif member.isfile():
                        destination.parent.mkdir(
                            parents=True, exist_ok=True, mode=0o700
                        )
                        source = tar.extractfile(member)
                        with source, open(destination, "wb") as out:
                            os.chmod(destination, 0o600)
                            shutil.copyfileobj(source, out)
                    else:
                        raise ValueError("Unsupported archive entry")
            self.run(["chown", "-R", "999:999", str(target)])
            self.write(marker, json.dumps({"snapshotId": id, "sha256": digest}))
            return {"restored": True}
        raise ValueError("Unknown data operation")

    def export_info(self, path, id):
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1048576), b""):
                digest.update(chunk)
        return {
            "snapshotId": id,
            "size": path.stat().st_size,
            "sha256": digest.hexdigest(),
        }

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.internet_pool.shutdown(wait=False, cancel_futures=True)
        self.inspection_pool.shutdown(wait=False, cancel_futures=True)


def install_data_routes(app, auth, settings):
    runtime = DataRuntime(settings)
    app.state.data_runtime = runtime
    router = APIRouter(prefix="/v1/data", dependencies=[Depends(auth)])

    @router.get("/capabilities")
    def capabilities():
        from ..modules.internet import available as internet_available,control_available,transport_available,relay_available,forward_available,dns_available,session_available
        return {
            "version": 1,
            "features": [
                *(["internet-wg-v1"] if internet_available() else []),
                *(["internet-wg-sessions-v1"] if session_available() else []),
                *(["internet-wg-dns-v1"] if dns_available() else []),
                *(["internet-control-v1"] if control_available() else []),
                *(["internet-transport-v1"] if transport_available() else []),
                *(["internet-relay-v1"] if relay_available() else []),
                *(["internet-wg-forward-v1"] if forward_available() else []),
                "public-proxy-v1",
                "public-proxy-route-options-v1",
                "public-proxy-failover-v1",
                "public-proxy-page-v1",
                "delivery-v1",
                "delivery-port-reconciliation-v1",
                "delivery-rolling-v1",
                "delivery-relocation-proof-v1",
                "data-task-wait-v1",
                "bundles",
                "bundle-volume-directories",
                "bundle-group-writable-directories",
                "otlp-signal-journals-v1",
                "bundle-registry-pull-v1",
                SOFTWARE_UPGRADE_GATE,
                "observability-journal-backup",
                "observability-journal-ha-outbox-v2",
                "observability-journal-virtual-age-v3",
                "observability-history-backup",
                "fencing",
                "snapshots",
                "encrypted-artifacts",
                "physical-restore",
            ],
        }

    @router.post("/tasks", status_code=202)
    def submit(body: DataTask, wait_seconds: float = Query(0, alias="waitSeconds", ge=0, le=5)):
        result = runtime.submit(body)
        if wait_seconds and result["status"] in ("queued", "running"):
            return runtime.wait(body.taskId, wait_seconds)
        return result

    @router.get("/tasks/{id}")
    def status(id: str):
        return runtime.status(id)

    @router.get("/instances/{id}/usage")
    def usage(id: str):
        from ..modules.container_metrics import usage as container_usage

        if not SAFE.fullmatch(id):
            raise HTTPException(422, "Invalid data instance")
        if not (runtime.root / "instances" / id / "compose.json").is_file():
            raise HTTPException(404, "Data instance not found")
        try:
            return container_usage(runtime, id)
        except RuntimeError:
            raise HTTPException(503, "Instance metrics unavailable") from None

    @router.get("/exports/{id}")
    def export(id: str):
        path = runtime.root / "exports" / (safe(id) + ".tar.gz")
        if not path.exists():
            raise HTTPException(404, "Snapshot not found")
        return FileResponse(path, media_type="application/octet-stream")

    app.include_router(router)
    from .deployment import install_observation_routes
    install_observation_routes(app, auth, runtime)
    from .backup_storage import install_backup_routes

    app.state.backup_storage = install_backup_routes(app, auth, runtime)
    return runtime
