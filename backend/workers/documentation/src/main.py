"""Dedicated documentation compiler, scalable through shared database leases."""

import logging
import signal
import threading

from platform_backend.infrastructure.documentation import (
    DocumentationGitHub,
    DocumentationS3,
)
from platform_backend.infrastructure.tracing import (
    start_worker_tracing,
    stop_worker_tracing,
)
from platform_backend.modules.documentation.repository import DocumentationRepository
from platform_backend.modules.documentation.service import DocumentationBuilder
from platform_backend.modules.identity.repository import IdentityRepository
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.vps.repository import Store
from platform_backend.settings import Settings


def main():
    logging.basicConfig(level=logging.INFO)
    settings = Settings.load()
    store = Store(config=settings)
    tracing = start_worker_tracing(store, "platform-documentation-worker")
    provider = DocumentationGitHub(settings)
    builder = DocumentationBuilder(
        DocumentationRepository(store.engine),
        ProjectRepository(store.engine),
        provider,
        DocumentationS3(settings),
        IdentityRepository(store.engine),
    )
    stopped = threading.Event()
    logger = logging.getLogger(__name__)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopped.set())
    try:
        while not stopped.is_set():
            try:
                if not builder.tick():
                    stopped.wait(settings.worker_poll_seconds)
            except Exception:
                logger.exception("Documentation worker tick failed")
                stopped.wait(settings.worker_poll_seconds)
    finally:
        provider.close()
        stop_worker_tracing(tracing)
        store.engine.dispose()


if __name__ == "__main__":
    main()
