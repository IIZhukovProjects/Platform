"""Entrypoint for replicated application delivery workers."""

import logging
import os
import signal
import threading

from platform_backend.app import create_app
from platform_backend.infrastructure.delivery.agents import Agents
from platform_backend.infrastructure.delivery.routes import Routes
from platform_backend.infrastructure.delivery.runner import CodegenWheel, DockerRunner
from platform_backend.infrastructure.tracing import (
    start_worker_tracing,
    stop_worker_tracing,
)
from platform_backend.infrastructure.vps.endpoints import resolver_scope
from platform_backend.modules.delivery.reconciliation import PortReconciler
from platform_backend.modules.delivery.rollout import Rollout
from platform_backend.modules.delivery.worker import DeliveryWorker
from platform_backend.modules.vps.repository import Store

logger = logging.getLogger(__name__)


def main():
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    store = Store()
    tracing = start_worker_tracing(store, "platform-delivery-worker")
    app = create_app(store=store, tracing=False)
    service = app.state.delivery
    role = os.getenv("PLATFORM_DELIVERY_WORKER_ROLE", "all")
    if role not in {"all", "build", "rollout"}:
        raise ValueError("PLATFORM_DELIVERY_WORKER_ROLE must be all, build or rollout")
    runner = DockerRunner(
        service.source,
        CodegenWheel(
            os.getenv(
                "PLATFORM_CODEGEN_RELEASES",
                "https://github.com/IIZhukovProjects/codegen/releases/download",
            ),
            os.getenv("PLATFORM_CODEGEN_WHEELS"),
        ),
        os.getenv("PLATFORM_DELIVERY_REGISTRY", ""),
        os.getenv("PLATFORM_DELIVERY_DOCKER_HOST", ""),
        architecture=os.getenv("PLATFORM_DELIVERY_ARCHITECTURE", "amd64"),
        docker_config=os.getenv("PLATFORM_DELIVERY_PUSH_CONFIG"),
        push_registry=os.getenv("PLATFORM_DELIVERY_PUSH_REGISTRY"),
    )
    agents = Agents(store)
    rollout = Rollout(service, agents, Routes(store, app.state.traffic, agents))
    reconciler = (
        PortReconciler(service, agents, rollout.routes, rollout)
        if role != "build"
        else None
    )
    worker = DeliveryWorker(
        service,
        app.state.identity.repository,
        runner if role != "rollout" else None,
        rollout if role != "build" else None,
        reconciler,
    )
    stopped = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stopped.set())

    def observe_ports():
        with resolver_scope(app.state.agent_resolver):
            while not stopped.is_set():
                try:
                    reconciler.schedule()
                except Exception:
                    logger.warning("Delivery port observation failed")
                stopped.wait(15)

    def migrate_hosts():
        from platform_backend.modules.vps.migration_worker import MigrationWorker
        migrations = MigrationWorker(app, store)
        with resolver_scope(app.state.agent_resolver):
            while not stopped.is_set():
                try:
                    migrations.tick()
                except Exception:
                    logger.error("VPS migration coordinator iteration failed")
                stopped.wait(2)

    migration_thread = (threading.Thread(target=migrate_hosts, daemon=True) if role != "build" else None)
    if migration_thread:
        migration_thread.start()

    observer = (
        threading.Thread(target=observe_ports, daemon=True) if reconciler else None
    )
    if observer:
        observer.start()
    try:
        with resolver_scope(app.state.agent_resolver):
            while not stopped.is_set():
                try:
                    busy = worker.tick()
                except Exception:
                    logger.error("Delivery worker iteration failed")
                    busy = False
                if not busy:
                    stopped.wait(store.config.worker_poll_seconds)
    finally:
        stopped.set()
        if observer:
            observer.join(timeout=5)
        service.source.provider.close()
        app.state.agent_resolver.close()
        stop_worker_tracing(tracing)
        store.engine.dispose()


if __name__ == "__main__":
    main()
