"""Cluster/backup worker; separate deployment from the native access worker."""

import logging
import signal
import threading

from platform_backend.infrastructure.data.backups import BackupManager
from platform_backend.infrastructure.data.provisioning import ClusterProvisioner
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from platform_backend.infrastructure.tracing import (
    start_worker_tracing,
    stop_worker_tracing,
)
from platform_backend.modules.data.repository import (
    DataRepository,
    infrastructure_repository,
)
from platform_backend.modules.data.service import (
    DataService,
    InfrastructureService,
    InfrastructureWorker,
)
from platform_backend.modules.identity.repository import IdentityRepository
from platform_backend.modules.observability.infrastructure_metrics import (
    InfrastructureMetrics,
)
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.secrets.repository import SecretRepository
from platform_backend.modules.secrets.service import SecretService
from platform_backend.modules.vps.repository import Store
from platform_backend.settings import Settings


def main():
    logging.basicConfig(level=logging.INFO)
    config = Settings.load()
    store = Store(config=config)
    tracing = start_worker_tracing(store, "platform-data-infra-worker")
    secrets = SecretService(
        SecretRepository(store.engine),
        ProjectRepository(store.engine),
        EncryptedSecretStorage(config, store.cipher),
    )
    data = DataService(
        DataRepository(store.engine),
        store.encrypt,
        store.decrypt,
        secrets.authorize_reference,
    )
    infrastructure = InfrastructureService(
        infrastructure_repository(store.engine), data, store
    )
    provisioner = ClusterProvisioner(
        infrastructure,
        secrets,
        config.data_allowed_networks,
        metrics=InfrastructureMetrics(store),
    )
    worker = InfrastructureWorker(
        infrastructure,
        IdentityRepository(store.engine).principal,
        provisioner,
        BackupManager(provisioner, config.data_allowed_networks),
    )
    stopped = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopped.set())
    try:
        while not stopped.is_set():
            try:
                busy = worker.tick()
            except Exception:
                logging.error("Data infrastructure worker iteration failed")
                busy = False
            if not busy:
                stopped.wait(config.worker_poll_seconds)
    finally:
        stop_worker_tracing(tracing)
        store.engine.dispose()


if __name__ == "__main__":
    main()
