"""Persist operation steps and lease ownership around build and rollout execution."""

import logging
import threading
import time
from contextlib import contextmanager
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import LeaseLost, guarded
from platform_backend.infrastructure.trace_jobs import consume
from platform_backend.modules.identity.permissions import Principal

from .repository import jobs, releases, snapshots

logger = logging.getLogger(__name__)


def recovery_migration_id(records, operation):
    """Inherit only the original child's exact, still-owned parent authority."""
    from .repository import jobs, plans
    from platform_backend.common.errors import DomainError
    original = records.one(jobs, operation["request"]["operationId"])
    if (original["applicationId"], original["environmentId"]) != (operation["applicationId"], operation["environmentId"]) or original["kind"] not in ("deploy", "rollback", "relocate"):
        raise DomainError("forbidden", "Recovery original delivery scope differs")
    plan = records.one(plans, original["request"]["planId"])
    if (plan["applicationId"], plan["environmentId"]) != (operation["applicationId"], operation["environmentId"]):
        raise DomainError("forbidden", "Recovery original plan scope differs")
    migration_id = plan.get("migrationId")
    if migration_id:
        if original["actorId"] != operation["actorId"]:
            raise DomainError("forbidden", "Migration recovery actor differs from its original child")
        import json
        from sqlalchemy import select
        from platform_backend.modules.vps import migration_state
        from platform_backend.modules.vps.migration_authority import require_delivery_child
        require_delivery_child(records.connection, migration_id, operation["applicationId"], operation["environmentId"])
        row = records.connection.execute(select(migration_state.operations).where(migration_state.operations.c.id == migration_id)).mappings().first()
        parent = json.loads(row["payload"]) if row else {}
        if row is None or row["actor"] != operation["actorId"] or not any(step.get("operationId") == original["id"] and step.get("childPlanId") == plan["id"] and step.get("recoveryIntent", {}).get("operationId") == original["id"] and step["recoveryIntent"].get("generation") == parent.get("retryGeneration", 0) and parent.get("retryGeneration", 0) > 0 for step in parent.get("steps", [])):
            raise DomainError("forbidden", "Recovery is not the explicitly retried migration child")
    return migration_id


class OperationContext:
    def __init__(self, service, operation, owner):
        self.service, self.operation, self.owner = service, operation, owner
        self.repository = service.repository

    def check(self, connection=None):
        migration_id = getattr(self, "migration_id", None)
        if migration_id:
            from platform_backend.modules.vps.migration_authority import require_delivery_child
            from contextlib import nullcontext
            with (nullcontext(connection) if connection is not None else self.repository.engine.connect()) as authority:
                require_delivery_child(authority, migration_id, self.operation["applicationId"], self.operation["environmentId"])
        if connection is not None:
            from .repository import Records

            self.repository.check(Records(connection), self.operation["id"], self.owner)
        else:
            with self.repository.transaction() as records:
                self.repository.check(records, self.operation["id"], self.owner)

    def persist(self):
        with self.repository.transaction(write=True) as records:
            self.repository.check(records, self.operation["id"], self.owner)
            records.save(jobs, self.operation["id"], self.operation)

    @contextmanager
    def step(self, name, **request):
        record = {"name": name, "status": "running", "startedAt": time.time()}
        if request:
            record["request"] = request
        self.operation["steps"].append(record)
        self.persist()
        from .step_logs import StepLog, active_log

        record["stepId"] = "step_" + uuid4().hex
        sink = StepLog(self, record)
        token = active_log.set(sink)
        self.persist()
        result = {}
        try:
            sink.event("Started " + name)
            yield result
        except Exception as exc:
            from .step_logs import redact

            message = (
                redact(str(exc), sink.secrets)[:1024]
                if isinstance(exc, DomainError)
                else "Delivery step failed; see diagnostics"
            )
            record.update(
                status="failed",
                finishedAt=time.time(),
                result=result,
                error=dict(
                    code="DELIVERY_STEP_FAILED", message=message, retryable=False
                ),
            )
            raise
        else:
            record.update(status="succeeded", finishedAt=time.time(), result=result)
        finally:
            try:
                sink.event("Finished " + name + ": " + record["status"])
                sink.finish()
                self.persist()
            except Exception:
                if record["status"] != "failed":
                    raise
                logger.warning("Step diagnostics persistence failed")
            finally:
                active_log.reset(token)

    def use(self, kind, identity):
        dependencies = self.operation.setdefault("dependencies", {})
        values = dependencies.setdefault(kind, [])
        if identity not in values:
            values.append(identity)
            self.persist()

    def attention(self, reason):
        self.operation["attention"] = reason
        self.persist()

    def activate(
        self,
        active,
        *,
        clients_need_refresh=None,
        target_hosts=None,
        placement_mode=None,
    ):
        with self.repository.transaction(write=True) as records:
            self.repository.check(records, self.operation["id"], self.owner)
            state = records.environment(self.operation["environmentId"])
            if state["operationId"] != self.operation["id"]:
                raise LeaseLost("Environment ownership lost")
            state.update(active=active.model_dump(), revision=state["revision"] + 1)
            if target_hosts is not None:
                configuration = {**state["configuration"], "hosts": target_hosts}
                if placement_mode is not None or "placementMode" in configuration:
                    configuration["placementMode"] = placement_mode or "manual"
                if configuration != state["configuration"]:
                    state["configuration"] = configuration
                    state["configurationRevision"] += 1
            if active.deploymentId == self.operation["id"]:
                state["active"]["configurationRevision"] = state[
                    "configurationRevision"
                ]
            if clients_need_refresh is not None:
                state["clientsNeedRefresh"] = clients_need_refresh
            elif active.deploymentId == self.operation["id"]:
                state["clientsNeedRefresh"] = False
            records.save_environment(state)

    def finish(self, status, result=None, error=None):
        with self.repository.transaction(write=True) as records:
            self.repository.check(records, self.operation["id"], self.owner)
            if self.operation["kind"] == "build" and status == "succeeded":
                # The delivery write lock serializes successful commits across replicas.
                previous, _ = records.latest_cache_release(
                    self.operation["applicationId"]
                )
                self.operation["cacheGeneration"] = previous + 1
            self.operation.update(
                status=status, result=result, error=error, finishedAt=time.time()
            )
            if self.operation["environmentId"]:
                state = records.environment(self.operation["environmentId"])
                state["operationId"] = (
                    self.operation["id"] if status == "needs_attention" else None
                )
                state["needsAttention"] = status == "needs_attention"
                if self.operation["kind"] == "reconcile":
                    state["reconcileRetryAfter"] = (
                        time.time() + 300 if status == "failed" else 0
                    )
                if not state["needsAttention"]:
                    state["pendingReservations"] = {}
                records.save_environment(state)
            records.save(
                jobs,
                self.operation["id"],
                self.operation,
                status=status,
                lease=None,
                owner=None,
            )


class DeliveryWorker:
    def __init__(self, service, identity, runner, rollout, reconciler=None):
        self.reconciler = reconciler
        self.service, self.identity, self.runner, self.rollout = (
            service,
            identity,
            runner,
            rollout,
        )
        self.owner = uuid4().hex

    def tick(self):
        repository = self.service.repository
        kinds = set()
        if self.runner is not None:
            kinds.add("build")
        if self.rollout is not None:
            kinds.update(
                (
                    "deploy",
                    "rollback",
                    "relocate",
                    "recover",
                    "undeploy",
                    "suspend",
                    "resume",
                )
            )
        if self.reconciler is not None:
            kinds.add("reconcile")
        operation = repository.claim(self.owner, kinds)
        if not operation:
            return False
        with consume(
            repository.engine, f"delivery.{operation['kind']}", operation["id"]
        ):
            return self._execute(repository, operation)

    def _execute(self, repository, operation):
        context = OperationContext(self.service, operation, self.owner)
        stopped = threading.Event()

        def heartbeat():
            while not stopped.wait(15):
                try:
                    repository.renew(operation["id"], self.owner)
                except LeaseLost:
                    return
                except SQLAlchemyError:
                    # Retry a temporary database interruption. Ownership checks
                    # still prevent work after the lease actually expires.
                    logger.warning("Delivery heartbeat could not reach the database")

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        cache = generation = None
        try:
            from platform_backend.modules.vps.migration_authority import migration_scope
            migration_id = None
            if operation["kind"] in ("relocate", "deploy", "rollback"):
                from .repository import plans
                with self.service.repository.transaction() as records:
                    migration_id = records.one(plans, operation["request"]["planId"]).get("migrationId")
            elif operation["kind"] == "recover":
                with self.service.repository.transaction() as records:
                    migration_id = recovery_migration_id(records, operation)
            context.migration_id = migration_id
            with guarded(context), migration_scope(migration_id):
                actor = (
                    Principal("service:control", True)
                    if operation["actorId"] == "service:control"
                    else self.identity.principal(operation["actorId"])
                )
                app = self.service.app(
                    actor, operation["applicationId"], "application.deploy"
                )
                if operation["kind"] == "build":
                    factory = getattr(self.runner, "build_cache", None)
                    if factory is not None:
                        cache = factory(app.projectId, operation)
                    result = self.build(context, cache)
                elif operation["kind"] in {"suspend", "resume"}:
                    from .suspension import execute

                    result = execute(self.rollout, actor, context)
                elif operation["kind"] == "undeploy":
                    from .undeploy import execute

                    result = execute(self.rollout, actor, context)
                elif operation["kind"] == "recover":
                    result = self.rollout.recover(actor, context)
                elif operation["kind"] == "reconcile":
                    result = self.reconciler.execute(actor, context)
                else:
                    result = self.rollout.execute(actor, context)
                context.finish("succeeded", result=result)
                generation = context.operation.get("cacheGeneration")
        except LeaseLost:
            logger.warning("Delivery lease lost for %s", operation["id"])
        except Exception as exc:  # noqa: BLE001 - worker boundary with sanitized errors
            logger.warning(
                "Delivery operation %s failed (%s)", operation["id"], type(exc).__name__
            )
            error = str(exc) if isinstance(exc, DomainError) else "Delivery step failed"
            try:
                if operation["kind"] == "suspend" and not operation.get("attention"):
                    from .suspension import abort_preflight

                    abort_preflight(context)
                context.finish(
                    "needs_attention"
                    if operation.get("attention") or operation["kind"] == "recover"
                    else "failed",
                    error=error,
                )
            except LeaseLost:
                pass
        finally:
            stopped.set()
            thread.join(timeout=2)
            if cache is not None:
                # A failed publication, lost lease or uncommitted release never
                # advances the cache. Local maintenance cannot alter a finished job.
                try:
                    cache.close(generation)
                except Exception:
                    logger.warning(
                        "Local build cache maintenance failed for %s", operation["id"]
                    )
        return True

    def build(self, context, cache=None):
        operation = context.operation
        with self.service.repository.transaction() as records:
            snapshot = records.one(snapshots, operation["request"]["snapshotId"])
            existing = records.one(
                releases, "release_" + operation["id"], required=False
            )
            if cache is not None:
                previous = records.latest_cache_release(operation["applicationId"])
        if existing:
            if cache is not None:
                cache.resume(existing)
            return {"releaseId": existing["id"], "snapshotId": snapshot["id"]}
        if cache is not None:
            cache.restore(*previous)
        options = {"cache": cache} if cache is not None else {}
        manifest, toolchain = self.runner.build(
            operation, snapshot, context.step, **options
        )
        context.check()
        with context.step("release"):
            self.service.register_components(operation["applicationId"], manifest)
            release = {
                "id": "release_" + operation["id"],
                "applicationId": operation["applicationId"],
                "buildId": operation["id"],
                "snapshotId": snapshot["id"],
                "commitSha": snapshot["commitSha"],
                "toolchain": toolchain,
                "manifest": manifest.model_dump(mode="json", by_alias=True),
                "createdAt": time.time(),
            }
            with self.service.repository.transaction(write=True) as records:
                self.service.repository.check(records, operation["id"], self.owner)
                records.add(
                    releases,
                    release["id"],
                    release,
                    application=release["applicationId"],
                )
        return {"releaseId": release["id"], "snapshotId": snapshot["id"]}
