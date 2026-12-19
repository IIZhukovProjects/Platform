"""Queue leasing, retries and execution lanes for VPS operations."""

import threading
import logging
import traceback
import json
from contextlib import contextmanager
from uuid import uuid4

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import AgentTaskFailure
from platform_backend.infrastructure.execution import (
    LeaseLost,
    ReceiptWaitExpired,
    guarded,
)
from platform_backend.infrastructure.trace_jobs import consume
from platform_backend.infrastructure.tracing import (
    PlatformTraceTargets,
    start_worker_tracing,
    stop_worker_tracing,
)
from platform_backend.infrastructure.vps.client import (
    AgentClient,
    agent_authority_scope,
)
from platform_backend.infrastructure.vps.control import AgentControlRoutes
from platform_backend.infrastructure.vps.endpoints import (
    AgentEndpointResolver,
    resolver_scope,
)
from platform_backend.modules.observability.recovery_staging import (
    INSPECT_RECEIPT_UNAVAILABLE,
    INSPECT_WITNESS_KIND,
)
from platform_backend.modules.vps import service as state
from platform_backend.modules.vps.operation_errors import (
    failure_details, failure_message, failure_result,
)
from platform_backend.modules.vps.repository import Store, agent_relay_credentials

from .dispatch import create_dispatcher
from .execution import JobExecution
from .jobs import AgentCommandFailure, read_observation


def run_job(store, job):
    from platform_backend.modules.vps.migration_authority import (
        migration_scope,
        require_parent,
    )
    from platform_backend.modules.vps.migration_state import operations as migrations
    from sqlalchemy import select

    migration_id = json.loads(job["input"]).get("_migrationId")

    def authorize():
        if migration_id:
            with store.engine.connect() as connection:
                parent = (
                    connection.execute(
                        select(migrations).where(migrations.c.id == migration_id)
                    )
                    .mappings()
                    .first()
                )
                if parent is None:
                    raise DomainError("forbidden", "Migration job parent is missing")
                require_parent(
                    connection, migration_id, parent["source"], parent["target"]
                )
        if job["kind"].startswith("observability."):
            from platform_backend.modules.observability.migration_job_authority import (
                require_vps_migration_job,
            )

            with store.engine.connect() as connection:
                require_vps_migration_job(connection, job)
        state.authorize_queued_command(store, job)

    authorize()
    with migration_scope(migration_id), agent_authority_scope(authorize):
        return create_dispatcher(AgentClient).execute(store, job)


def observe_once(store, resolver=None, trace_targets=None):
    probe = store.claim_probe()
    if probe is None:
        return False
    try:
        with resolver_scope(resolver):
            sample = read_observation(store, probe["host"], AgentClient, trace_targets)
    except Exception as exc:
        store.finish_probe(probe, error=type(exc).__name__)
    else:
        try:
            store.finish_probe(probe, sample)
        except ValueError as exc:
            store.finish_probe(probe, error=type(exc).__name__)
    return True


@contextmanager
def lease_heartbeat(store, job):
    """Always stop renewal, including when finalization or audit raises."""
    stop = threading.Event()

    execution = JobExecution(store, job)

    def heartbeat():
        while not stop.wait(store.config.heartbeat_seconds):
            try:
                if not store.heartbeat(job):
                    execution.lost.set()
                    return
            except Exception:
                execution.lost.set()
                return

    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        yield execution
    finally:
        stop.set()
        thread.join(timeout=1)


def once(store, owner, lane=None, *, resolver=None):
    job = store.claim(owner, lane=lane)
    if not job:
        return False
    with consume(store.engine, job["kind"], job["id"]):
        return _execute(store, job, resolver)


def prepare_agent_for_job(store, job):
    if job["kind"] == "internet.reconcile":
        return
    if job["kind"] in (
        "internet.transport.dispatch",
        "internet.relay.dispatch",
        "internet.wg-forward.dispatch",
        INSPECT_WITNESS_KIND,
    ):
        # Typed deliveries require an already enrolled agent. They cannot
        # create one, even for configure/withdraw. The dispatcher reads the
        # existing row; the typed handler takes ordered authority locks and
        # revalidates exact stored input at each I/O boundary and final ACK.
        return
    state.ensure_agent(store, job["host_id"])


# These handlers bind native task IDs to the immutable job ID/payload. A retry
# reauthorizes before every I/O boundary and observes the same durable receipt.
DATABASE_RETRY_KINDS = frozenset({
    "internet.transport.dispatch", "internet.relay.dispatch",
    "internet.wg-forward.dispatch", "agent.control.apply",
})
DATABASE_RETRY_STATES = frozenset({
    "40P01", "40001", "55P03", "57014", "53300",
    "08000", "08001", "08003", "08006", "08007", "08P01",
    "57P01", "57P02", "57P03",
})


def database_retry_delay(job, error):
    from sqlalchemy.exc import OperationalError

    if (job["kind"] not in DATABASE_RETRY_KINDS or job["fence"] >= 3
            or not isinstance(error, OperationalError)):
        return None
    details = failure_details(failure_result(error))
    if details.get("sqlState") not in DATABASE_RETRY_STATES:
        return None
    return min(30, 2 ** job["fence"])


def log_operation_failure(job, error):
    # Never use exc_info/str(error): DBAPI exceptions include SQL and bindings.
    details = failure_details(failure_result(error))
    frames = traceback.extract_tb(error.__traceback__, limit=-8)
    location = " > ".join(
        f"{frame.filename.rsplit('/', 1)[-1]}:{frame.name}:{frame.lineno}"
        for frame in frames
    ) or "-"
    logging.getLogger(__name__).warning(
        "VPS operation attempt failed: operation_id=%s kind=%s host_id=%s attempt=%s "
        "error_type=%s sqlstate=%s location=%s",
        job["id"], job["kind"], job["host_id"], job["fence"],
        type(error).__name__, details.get("sqlState", "-"), location,
    )


def _execute(store, job, resolver):
    attempt_failure = {}
    with lease_heartbeat(store, job) as execution:
        try:
            with guarded(execution), resolver_scope(resolver):
                prepare_agent_for_job(store, job)
                state.step(
                    store, job["id"], job["kind"], "running", attempt=job["fence"]
                )
                result = run_job(store, job)
            execution.check()
            store.finish(job, "succeeded", result)
        except LeaseLost:
            return True
        except ReceiptWaitExpired as exc:
            log_operation_failure(job, exc)
            from .control import control_retry_delay

            delay = control_retry_delay(store, job, exc)
            if delay is not None:
                store.retry(job, delay, "CONTROL_RECEIPT_RETRY")
            else:
                store.finish(
                    job,
                    "needs_attention",
                    {"commandId": job["id"], "remoteMayBeRunning": True},
                    error="RECEIPT_WAIT_EXPIRED",
                )
        except AgentTaskFailure as exc:
            log_operation_failure(job, exc)
            store.finish(job, "needs_attention", error=exc.error_code)
        except AgentCommandFailure as exc:
            log_operation_failure(job, exc)
            store.finish(
                job, exc.status, exc.result, error="AGENT_COMMAND_" + exc.status.upper()
            )
        except Exception as exc:
            attempt_failure = failure_result(exc)
            log_operation_failure(job, exc)
            import httpx
            import paramiko

            from .control import control_retry_delay

            delay = control_retry_delay(store, job, exc)
            retryable = isinstance(
                exc,
                (
                    paramiko.AuthenticationException,
                    paramiko.SSHException,
                    httpx.ConnectTimeout,
                    httpx.ConnectError,
                ),
            )
            inspection_unavailable = (
                job["kind"] == INSPECT_WITNESS_KIND
                and isinstance(exc, DomainError)
                and exc.code == "unavailable"
            )
            error = (
                INSPECT_RECEIPT_UNAVAILABLE
                if inspection_unavailable
                else type(exc).__name__
            )
            database_delay = database_retry_delay(job, exc)
            if database_delay is not None:
                if store.retry(job, database_delay, "DATABASE_TRANSIENT_RETRY"):
                    # retry releases ownership; finally must not finalize that
                    # job. Preserve this attempt's diagnostic event explicitly.
                    state.step(
                        store, job["id"], job["kind"], "queued", attempt=job["fence"],
                        details={"code": "DATABASE_TRANSIENT_RETRY",
                                 "message": failure_message("DATABASE_TRANSIENT_RETRY", attempt_failure),
                                 **failure_details(attempt_failure)},
                    )
            elif delay is not None:
                store.retry(job, delay, "CONTROL_CHANNEL_RETRY")
            elif (retryable or inspection_unavailable) and job["fence"] < 3:
                store.retry(job, min(30, 2 ** job["fence"]), error)
            else:
                store.finish(job, "needs_attention", attempt_failure, error=error)
                if job["kind"] == "vps.onboard":
                    store.save_host(job["host_id"], status="failed")
        finally:
            final = store.get_job(job["id"])
            if (
                final["fence"] != job["fence"]
                or final["owner"] != job["owner"]
                or final["status"] == "running"
            ):
                return True
            state.step(
                store,
                job["id"],
                job["kind"],
                "succeeded"
                if final["status"] == "succeeded"
                else "queued"
                if final["status"] == "queued"
                else "failed",
                attempt=job["fence"],
                details={
                    "code": final["error"],
                    "message": failure_message(final["error"], attempt_failure or json.loads(final["result"])),
                    **failure_details(attempt_failure or json.loads(final["result"])),
                } if final["error"] else {},
            )
            if (
                final["status"] not in ("queued", "running")
                and final["fence"] == job["fence"]
            ):
                for item in state.operation_steps(store, job["id"]):
                    if item["status"] == "running" and item["attempt"] == job["fence"]:
                        state.step(
                            store,
                            job["id"],
                            item["key"],
                            "needs_attention",
                            attempt=job["fence"],
                            details={"code": final["error"] or "WORKFLOW_INTERRUPTED"},
                        )
            state.audit(
                store,
                job["host_id"],
                job["kind"] + ".finished",
                actor="worker",
                operation_id=job["id"],
                details={
                    "status": final["status"],
                    "error": final["error"],
                    "actorUserId": job.get("actor_user_id"),
                },
            )
    return True


def main():
    import signal
    import time

    from platform_backend.modules.traffic.repository import TrafficRepository

    from .monitoring import schedule_monitoring
    from .observability_dns import schedule_dns
    from .traffic import schedule_certificates

    store = Store()
    tracing = start_worker_tracing(store, "platform-vps-worker")
    trace_targets = PlatformTraceTargets(store) if tracing else None
    resolver = AgentEndpointResolver(
        lambda url: agent_relay_credentials(store, url),
        enabled=store.config.ssh_fallback,
        control_lookup=AgentControlRoutes(store),
    )
    owner = "worker_" + uuid4().hex
    stop = threading.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda *_: stop.set())

    from platform_backend.modules.observability.alert_worker import AlertWorker
    from platform_backend.modules.observability.backup_schedule import BackupSchedules
    from platform_backend.modules.observability.journal_backups import JournalBackups
    from platform_backend.modules.observability.repository import ZoneRepository

    schedules = BackupSchedules(JournalBackups(ZoneRepository(store)))
    from platform_backend.modules.observability.zones import ZoneService
    from platform_backend.modules.projects.repository import ProjectRepository

    zones = ZoneService(
        ZoneRepository(store),
        ProjectRepository(store.engine),
        store.host,
        store.get_job,
        store.decrypt,
    )
    alerts = AlertWorker(store, zones)
    alert_thread = threading.Thread(target=alerts.run, args=(stop,), daemon=True)
    alert_thread.start()
    from .host_metrics import HostMetricsRelay

    # Separate bounded readers keep slow telemetry off health/control lanes.
    metric_threads = [
        threading.Thread(
            target=HostMetricsRelay(store, resolver).run, args=(stop,), daemon=True
        )
        for _ in range(2)
    ]
    for thread in metric_threads:
        thread.start()

    def observations():
        next_control_check = 0
        next_inventory_check = 0
        while not stop.is_set():
            try:
                if time.monotonic() >= next_control_check:
                    next_control_check = time.monotonic() + 15
                    from platform_backend.modules.vps.control_delivery import (
                        service_for_store as control_service,
                    )

                    control_service(store).renew_due()
                if time.monotonic() >= next_inventory_check:
                    next_inventory_check = time.monotonic() + 60
                    schedule_dns(store)
                    schedule_monitoring(store)
                    schedule_certificates(store)
                    TrafficRepository(store).schedule_observations()
                    schedules.tick()
                queried = observe_once(store, resolver, trace_targets)
                manual = once(
                    store, owner + "_observe", lane="observe", resolver=resolver
                )
                if not queried and not manual:
                    stop.wait(store.config.worker_poll_seconds)
            except Exception as exc:
                print("Observation worker error: " + type(exc).__name__, flush=True)
                stop.wait(2)

    def journal_jobs():
        while not stop.is_set():
            try:
                if not once(
                    store, owner + "_backup", lane="obs-backup", resolver=resolver
                ):
                    stop.wait(store.config.worker_poll_seconds)
            except Exception as exc:
                print("Journal backup worker error: " + type(exc).__name__, flush=True)
                stop.wait(2)

    def internet_jobs():
        while not stop.is_set():
            try:
                if not once(
                    store, owner + "_internet", lane="internet", resolver=resolver
                ):
                    stop.wait(store.config.worker_poll_seconds)
            except Exception as exc:
                print(
                    "Internet receipt worker error: " + type(exc).__name__, flush=True
                )
                stop.wait(2)

    internet_worker = threading.Thread(target=internet_jobs, daemon=True)
    internet_worker.start()
    observer = threading.Thread(target=observations, daemon=True)
    journal_worker = threading.Thread(target=journal_jobs, daemon=True)
    journal_worker.start()
    observer.start()

    def controls(index):
        identity = owner if index == 0 else owner + "_control_" + str(index)
        while not stop.is_set():
            try:
                # Mutations retain per-host exclusion. Bounded read-only probes
                # may overlap their network waits without starving older changes.
                if not once(store, identity, lane="control", resolver=resolver):
                    stop.wait(store.config.worker_poll_seconds)
            except Exception as exc:
                print("Control worker error: " + type(exc).__name__, flush=True)
                stop.wait(2)

    control_threads = [
        threading.Thread(target=controls, args=(index,), daemon=True)
        for index in range(1, store.config.control_workers)
    ]
    for thread in control_threads:
        thread.start()
    try:
        controls(0)
    finally:
        stop.set()
        for thread in control_threads:
            thread.join(timeout=5)
        observer.join(timeout=5)
        journal_worker.join(timeout=5)
        internet_worker.join(timeout=5)
        alert_thread.join(timeout=8)
        for thread in metric_threads:
            thread.join(timeout=12)
        resolver.close()
        stop_worker_tracing(tracing)
        store.engine.dispose()


if __name__ == "__main__":
    main()
