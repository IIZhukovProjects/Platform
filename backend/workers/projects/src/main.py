"""Durable project synchronization worker. All replicas share the catalog queue."""

import logging
import signal
import threading

from platform_backend.settings import Settings
from platform_backend.modules.vps.repository import Store
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.projects.service import ProjectSynchronizer
from platform_backend.infrastructure.github import GitHubProvider


def main():
    logging.basicConfig(level=logging.INFO)
    settings = Settings.load()
    store = Store(config=settings)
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
        store.engine.dispose()


if __name__ == "__main__":
    main()
