"""Durable data tasks in the existing agent: fenced bundles, snapshots, artifacts."""

import fcntl
import hashlib
import hmac
import json
import os
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from opentelemetry.trace import SpanKind
from pydantic import BaseModel, Field, SecretStr

from ..infrastructure.software_gate import CAPABILITY as SOFTWARE_UPGRADE_GATE
from ..infrastructure.tracing import span, trace_call
from .data import (
    bundles,
    cold_archive,
    cold_images,
    cold_retire,
    cold_target,
    services,
    snapshots,
)
from .network import tasks as network_tasks
from .observability import collector_replay, dns_patch
from .observability import images as observability_images
from .observability import tasks as observability_tasks
from .observability.collector_retirement import retire as observability_retire
from .observability.site_transfer import probe as observability_probe
from .observability.site_transfer import transfer as observability_transfer
from .proxy import tasks as proxy_tasks
from .validation import SAFE, safe

DATA_HANDLERS = {
    "retire-observability-source": cold_retire.perform,
    "cold-volume-retire": cold_retire.perform,
    "cold-image-export": cold_images.perform,
    "cold-image-import": cold_images.perform,
    "patch-observability-dns": dns_patch.perform,
    "cold-volume-images": cold_archive.perform,
    "cold-volume-status": cold_archive.perform,
    "cold-volume-export": cold_archive.perform,
    "cold-volume-import": cold_archive.perform,
    "internet-wg-sessions": network_tasks.perform,
    "internet-wg-forward": network_tasks.perform,
    "internet-relay": network_tasks.perform,
    "internet-transport": network_tasks.perform,
    "internet-control": network_tasks.perform,
    "internet-wg": network_tasks.perform,
    "public-proxy": proxy_tasks.perform,
    "public-certificate": proxy_tasks.perform,
    "apply": bundles.apply_bundle,
    "stage-observability-site": bundles.apply_bundle,
    "inspect": bundles.inspect_bundle,
    "stop": bundles.control_bundle,
    "start": bundles.control_bundle,
    "destroy": bundles.destroy_bundle,
    "garage": services.garage,
    "postgres-sanitize": services.sanitize_postgres,
    "snapshot": snapshots.snapshot,
    "restore": snapshots.restore,
    "remove-snapshot": snapshots.remove_snapshot,
    "snapshot-history": observability_tasks.history,
    "snapshot-observability-site": observability_transfer,
    "restore-observability-site": observability_transfer,
    "probe-observability-site": observability_probe,
    "retire-observability-collector": observability_retire,
    "export-observability-images": observability_images.perform,
    "import-observability-images": observability_images.perform,
    "prepare-observability-retirement": collector_replay.prepare,
    "start-observability-retirement": collector_replay.start,
    "prove-observability-retirement": collector_replay.proof,
    "restore-history": observability_tasks.history,
    "journal-status": observability_tasks.journal_status,
    "snapshot-journal": observability_tasks.journal_snapshot,
    "restore-journal": observability_tasks.journal_snapshot,
}


class DataTask(BaseModel):
    taskId: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,90}$")
    instanceId: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,90}$")
    fence: int = Field(ge=1)
    action: str = Field(
        pattern=r"^(cold-volume-images|cold-volume-status|cold-volume-export|cold-volume-import|apply|inspect|stop|start|garage|snapshot|restore|remove-snapshot|postgres-sanitize|destroy|journal-status|snapshot-journal|restore-journal|snapshot-history|restore-history|snapshot-observability-site|restore-observability-site|stage-observability-site|probe-observability-site|retire-observability-collector|public-proxy|public-certificate|delivery-start|delivery-stop|delivery-restore|delivery-command|delivery-gateway|delivery-repair|internet-wg|internet-control|internet-transport|internet-relay|internet-wg-forward|internet-wg-sessions|delivery-paused-reconfigure|delivery-paused-reconfigure-finish|delivery-paused-retire|delivery-paused-proof|delivery-paused-export|delivery-paused-import|cold-image-export|cold-image-import|cold-volume-retire|prepare-observability-retirement|start-observability-retirement|prove-observability-retirement|export-observability-images|import-observability-images|patch-observability-dns|retire-observability-source)$"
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
        return (
            isinstance(body, dict)
            and set(body) == {"operation", "grant"}
            and body["operation"] == "inspect"
            and isinstance(body["grant"], dict)
        )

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
                pool = (
                    self.internet_pool
                    if request.action
                    in (
                        "internet-wg",
                        "internet-control",
                        "internet-transport",
                        "internet-relay",
                        "internet-wg-forward",
                        "internet-wg-sessions",
                    )
                    else self.pool
                )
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
            if (
                result["status"] not in ("queued", "running")
                or time.monotonic() >= deadline
            ):
                return result
            time.sleep(min(0.05, max(0, deadline - time.monotonic())))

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
                if (root / "platform-handover.json").exists():
                    raise ValueError("Control runtime is reserved by a native handover")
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
            if request.action == "internet-wg-sessions":
                from ..modules.internet import session_fence

                if request.fence != session_fence(payload):
                    raise ValueError("Session read fence differs from permission")
            if request.action == "internet-control" and request.fence != payload.get(
                "revision"
            ):
                raise ValueError("Control task fence does not match immutable delivery")
            if request.action == "internet-transport":
                from ..modules.internet import transport_authority

                if request.fence != transport_authority(payload)["sequence"]:
                    raise ValueError(
                        "Transport task fence does not match immutable delivery"
                    )
            if request.action == "internet-wg-forward":
                from ..modules.internet import forward_fence

                if request.fence != forward_fence(payload):
                    raise ValueError(
                        "WG forward fence differs from immutable permission"
                    )
            if request.action == "internet-relay":
                from ..modules.internet import relay_fence

                if request.fence != relay_fence(payload):
                    raise ValueError(
                        "Relay task fence does not match immutable delivery"
                    )
            with self.instance(
                request.instanceId,
                request.fence,
                observe=request.action == "journal-status",
            ) as root:
                result = self.perform(root, request.action, payload)
                if request.action.startswith("cold-"):
                    cold_archive.sync_path(root.parent, directory=True)
                    cold_archive.sync_path(self.root, directory=True)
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

                result["errorCode"] = (
                    exc.code
                    if isinstance(exc, PublicProxyError)
                    else "PUBLIC_PROXY_ACME_FAILED"
                    if request.action == "public-certificate"
                    else "PUBLIC_PROXY_APPLY_FAILED"
                )
            status = "failed"
        with self.connect() as c:
            c.execute(
                "UPDATE tasks SET status=?,result=? WHERE id=?",
                (status, json.dumps(result), request.taskId),
            )

    def perform(self, root, action, payload):
        if action.startswith("delivery-"):
            from .delivery.runtime import DeploymentRuntime

            return DeploymentRuntime(self, root).perform(action, payload)
        handler = DATA_HANDLERS.get(action)
        if handler is None:
            raise ValueError("Unknown data operation")
        return handler(self, root, action, payload)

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
        from ..modules.internet import available as internet_available
        from ..modules.internet import (
            control_available,
            dns_available,
            forward_available,
            relay_available,
            session_available,
            transport_available,
        )

        return {
            "version": 1,
            "features": [
                "observability-site-transfer-v1",
                "observability-image-transfer-v1",
                "observability-collector-retirement-v1",
                "observability-collector-replay-v1",
                "observability-footprint-v1",
                "observability-dns-patch-v1",
                "platform-installation-inventory-v1",
                "platform-private-api-relay-v1",
                *(
                    ["platform-control-runtime-handover-v1"]
                    if hasattr(app.state, "platform_guardian")
                    else []
                ),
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
                "delivery-paused-transfer-v1",
                "delivery-v1",
                "delivery-command-logs-v1",
                "delivery-inventory-v1",
                "delivery-port-reconciliation-v1",
                "delivery-rolling-v1",
                "delivery-gateway-publication-v1",
                "delivery-relocation-proof-v1",
                "data-task-wait-v1",
                "cold-data-volume-v1",
                "cold-data-target-v1",
                "observability-source-retirement-v1",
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

    @app.get("/v1/platform/installation", dependencies=[Depends(auth)])
    def platform_installation():
        from .platform_installation import inventory

        return inventory(runtime)

    @router.get("/observability-dns-proof")
    def observability_dns_proof():
        from ..modules.configuration import HostConfigurator

        try:
            if not (settings.state_dir / "configuration" / "desired.json").is_file():
                raise ValueError("Configured hub is required")
            return dns_patch.inspect(
                HostConfigurator(settings.state_dir, settings=settings)
            )
        except Exception:
            raise HTTPException(
                409, "Canonical observability DNS proof is unavailable"
            ) from None

    @router.post("/tasks", status_code=202)
    def submit(
        body: DataTask, wait_seconds: float = Query(0, alias="waitSeconds", ge=0, le=5)
    ):
        result = runtime.submit(body)
        if wait_seconds and result["status"] in ("queued", "running"):
            return runtime.wait(body.taskId, wait_seconds)
        return result

    @router.get("/tasks/{id}")
    def status(id: str):
        return runtime.status(id)

    @router.get("/instances/{id}/observability-fence")
    def observability_fence(id: str):
        from .observability.footprint import current_fence

        if not SAFE.fullmatch(id):
            raise HTTPException(422, "Invalid observability instance")
        root = runtime.root / "instances" / id
        try:
            return {
                "currentFence": current_fence(root),
                "installed": (root / "compose.json").exists(),
            }
        except (ValueError, OSError):
            raise HTTPException(
                409, "Observability native fence is unavailable"
            ) from None

    @router.get("/instances/{id}/observability-footprint")
    def observability_footprint(id: str):
        from .observability.footprint import footprint

        if not SAFE.fullmatch(id):
            raise HTTPException(422, "Invalid observability instance")
        try:
            root = runtime.root / "instances" / id
            result = footprint(root)
            result["imageProof"] = observability_images.describe(runtime, root)
            result["disk"] += 3 * result["imageProof"]["archiveMaxBytes"]
            result["running"] = bool(
                runtime.compose(root, "ps", "--status", "running", "--quiet").strip()
            )
            try:
                collector_replay.configs(root)
                result["collectorReplaySupported"] = True
            except (ValueError, KeyError, OSError):
                result["collectorReplaySupported"] = False
            try:
                collector_replay.configs(root, embedded=True)
                result["embeddedCollectorReplaySupported"] = True
            except (ValueError, KeyError, OSError):
                result["embeddedCollectorReplaySupported"] = False
            return result
        except (ValueError, KeyError, OSError):
            raise HTTPException(
                409, "Observability resource estimate is unavailable"
            ) from None

    @router.get("/instances/{id}/cold-target")
    def cold_target_admission(id: str):
        return cold_target.inspect_target(runtime, id)

    @router.get("/instances/{id}/cold-footprint")
    def cold_footprint(id: str):
        root = runtime.root / "instances" / safe(id)
        if not (root / "compose.json").is_file():
            raise HTTPException(404, "Data instance not found")
        return cold_archive.footprint(runtime, root)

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
    from .delivery.runtime import install_observation_routes

    install_observation_routes(app, auth, runtime)
    from .data.backups import install_backup_routes

    app.state.backup_storage = install_backup_routes(app, auth, runtime)
    return runtime
