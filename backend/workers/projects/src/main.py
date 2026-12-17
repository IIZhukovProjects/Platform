"""Durable project synchronization worker. All replicas share the catalog queue."""

import logging
import signal
import threading

from platform_backend.infrastructure.github import GitHubProvider
from platform_backend.infrastructure.tracing import (
    start_worker_tracing,
    stop_worker_tracing,
)
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.projects.service import ProjectSynchronizer
from platform_backend.modules.vps.repository import Store
from platform_backend.settings import Settings


def main():
    logging.basicConfig(level=logging.INFO)
    settings = Settings.load()
    store = Store(config=settings)
    tracing = start_worker_tracing(store, "platform-projects-worker")
    github = GitHubProvider(settings)
    worker = ProjectSynchronizer(
        ProjectRepository(store.engine),
        {"github": github},
        interval=settings.project_sync_seconds,
    )
    stopped = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopped.set())
    try:
        while not stopped.is_set():
            try:
                busy = worker.tick()
            except Exception:
                logging.exception("Project worker iteration failed")
                busy = False
            if not busy:
                stopped.wait(settings.worker_poll_seconds)
    finally:
        github.close()
        stop_worker_tracing(tracing)
        store.engine.dispose()


if __name__ == "__main__":
    main()
