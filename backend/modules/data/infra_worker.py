"""Infrastructure queue runner. Leases fence orchestration and agent tasks."""

import threading
import time
from contextlib import contextmanager
from uuid import uuid4

from platform_backend.common.errors import AgentApplyFailed, DomainError
from platform_backend.infrastructure.trace_jobs import consume
from platform_backend.modules.identity.permissions import Principal


class Context:
    def __init__(self, service, job, cancelled):
        self.service = service
        self.job = job
        self.cancelled = cancelled
        self.request = service.store.decrypt(job["request"])
        if self.request.pop("jobId", None) != job["id"]:
            raise DomainError("unavailable", "Invalid infrastructure request context")

    def check(self):
        if self.cancelled.is_set():
            raise DomainError("conflict", "Infrastructure lease lost")

    def require_lease(self, records):
        current = records.job(self.job["id"])
        if (
            current.get("owner") != self.job["owner"]
            or current.get("fence") != self.job["fence"]
            or current["status"] != "running"
            or current.get("lease", 0) < time.time()
        ):
            raise DomainError("conflict", "Infrastructure lease lost")

    @contextmanager
    def transaction(self):
        self.check()
        with self.service.repository.transaction() as records:
            self.require_lease(records)
            yield records

    @contextmanager
    def read_transaction(self):
        """Lease-checked public metadata only; no secrets, native I/O or writes.

        Shared catalog authority freezes cluster/node configuration while queue
        heartbeats can still progress. Later effects must use their own existing
        fenced transaction; this snapshot never grants permission to mutate.
        """
        self.check()
        with self.service.repository.authorization_transaction() as records:
            self.require_lease(records)
            yield records

    def save(self):
        self.check()
        self.service.repository.checkpoint(
            self.job,
            self.service.store.encrypt({"jobId": self.job["id"], **self.request}),
        )


class InfrastructureWorker:
    def __init__(self, service, principal_for, provisioner, backup_manager, owner=None):
        self.service = service
        self.repository = service.repository
        self.principal_for = principal_for
        self.provisioner = provisioner
        self.backups = backup_manager
        self.owner = owner or uuid4().hex
        self.last_cleanup = 0
        from .relocation import execute as relocate
        self.handlers = {
            "relocate": lambda ctx: relocate(provisioner, ctx),
            "apply": provisioner.apply,
            "restore": backup_manager.restore,
            "backup": backup_manager.backup,
            "observe": provisioner.observe,
            "stop": provisioner.stop,
            "start": lambda ctx: (
                backup_manager.start_from_suspension(ctx)
                if "suspensionRestore" in ctx.request
                else provisioner.start(ctx)
            ),
            "decommission": provisioner.decommission,
            "copy-backup": backup_manager.copy,
            "delete-backup-copy": backup_manager.delete_copy,
            "provision-resource": provisioner.provision_resource,
            "create-grant": provisioner.create_grant,
            "revoke-grant": provisioner.revoke_grant,
        }

    def tick(self):
        if time.monotonic() - self.last_cleanup > 60:
            self.repository.cleanup_observations()
            self.last_cleanup = time.monotonic()
        self.service.schedule()
        job = self.repository.claim(self.owner)
        if not job:
            return False
        with consume(self.repository.engine, "data.infrastructure", job["id"]):
            return self._execute(job)

    def _execute(self, job):
        stopped = threading.Event()
        cancelled = threading.Event()

        def heartbeat():
            while not stopped.wait(3):
                try:
                    if not self.repository.heartbeat(job):
                        cancelled.set()
                        return
                except Exception:
                    cancelled.set()
                    return

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        attempted = False
        try:
            if job["actorId"] == "service:control" or (
                job["actorId"],
                job["action"],
            ) in (
                ("service:backup", "backup"),
                ("service:observe", "observe"),
            ):
                actor = Principal(job["actorId"], True)
            else:
                actor = self.principal_for(job["actorId"])
            permission = {
                "relocate": "data.placement.approve",
                "apply": "data.placement.approve",
                "restore": "data.restore",
                "backup": "data.backup.request",
                "observe": "data.cluster.manage",
                "stop": "data.cluster.manage",
                "start": "data.cluster.manage",
                "decommission": "data.cluster.delete",
                "copy-backup": "data.backup.manage",
                "delete-backup-copy": "data.backup.manage",
                "provision-resource": "data.resource.manage",
                "create-grant": "data.grants.manage",
                "revoke-grant": "data.grants.manage",
            }[job["action"]]
            with self.repository.authorization_transaction() as records:
                cluster = records.catalog.one("clusters", job["clusterId"])
                self.service.data._require(actor, permission, cluster)
            ctx = Context(self.service, job, cancelled)
            if job["action"] == "start" and "suspensionRestore" in ctx.request:
                self.service.data._require(actor, "data.restore", cluster)
            attempted = True
            self.handlers[job["action"]](ctx)
            self.repository.finish(job, "succeeded")
        except Exception as exc:
            self.repository.finish(
                job,
                "outcome-unknown"
                if attempted
                and not (
                    job["action"] == "apply"
                    and isinstance(exc, AgentApplyFailed)
                    and cluster.profile == "single"
                )
                and job["action"] not in ("backup", "copy-backup", "observe")
                else "failed",
                str(exc)
                if isinstance(exc, DomainError)
                else "Infrastructure operation did not finish; inspect nodes and reconcile before resuming",
            )
        finally:
            stopped.set()
            thread.join(timeout=4)
        return True
