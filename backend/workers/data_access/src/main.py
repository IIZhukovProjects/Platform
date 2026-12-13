"""Durable data access process; all replicas share data_access_jobs."""

import logging
import signal
import threading
from platform_backend.infrastructure.tracing import start_worker_tracing, stop_worker_tracing
from platform_backend.settings import Settings
from platform_backend.modules.vps.repository import Store
from platform_backend.modules.data.repository import DataRepository
from platform_backend.modules.data.service import DataService
from platform_backend.modules.data.service import AccessWorker
from platform_backend.modules.identity.repository import IdentityRepository
from platform_backend.modules.identity.service import Principal
from platform_backend.modules.secrets.repository import SecretRepository
from platform_backend.modules.secrets.service import SecretService
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from platform_backend.infrastructure.data.browser import BrowserRegistry
from platform_backend.modules.data.wakeup import access_waiter


def main():
    logging.basicConfig(level=logging.INFO)
    config = Settings.load()
    store = Store(config=config)
    tracing = start_worker_tracing(store, "platform-data-access-worker")
    secrets = SecretService(
        SecretRepository(store.engine),
        ProjectRepository(store.engine),
        EncryptedSecretStorage(config, store.cipher),
    )
    service = DataService(
        DataRepository(store.engine),
        store.encrypt,
        store.decrypt,
        secrets.authorize_reference,
    )
    worker = AccessWorker(
        service,
        IdentityRepository(store.engine).principal,
        lambda id: secrets.reveal(Principal("service:data-access", True), id)["value"],
        BrowserRegistry(config.data_allowed_networks),
    )
    stopped = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopped.set())
    try:
        with access_waiter(store.engine, stopped, config.worker_poll_seconds) as wait_for_work:
            while not stopped.is_set():
                try:
                    busy = worker.tick()
                except Exception:
                    # Driver errors can contain credentials or submitted values.
                    logging.error("Data access worker iteration failed")
                    busy = False
                if not busy:
                    wait_for_work()
    finally:
        stop_worker_tracing(tracing)
        store.engine.dispose()


if __name__ == "__main__":
    main()
