"""One durable synchronization attempt, independent of HTTP and worker scheduling."""

import logging
import threading
from uuid import uuid4

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.trace_jobs import consume

from .manifests import ManifestScanner
from .providers import ProviderRegistry

logger = logging.getLogger(__name__)


class ProjectSynchronizer:
    def __init__(self, repository, providers, *, scanner=None, interval=600):
        self.repository = repository
        self.providers = ProviderRegistry(providers)
        self.scanner = scanner or ManifestScanner()
        self.interval = interval
        self.owner = uuid4().hex

    def tick(self):
        self.repository.schedule(self.interval)
        claim = self.repository.claim(self.owner)
        if claim is None:
            return False
        with consume(self.repository.engine, "projects.sync", claim["job"].id):
            return self._execute(claim)

    def _execute(self, claim):
        stopped = threading.Event()

        def heartbeat():
            while not stopped.wait(15):
                try:
                    if not self.repository.renew(claim):
                        return
                except Exception:
                    logger.exception("Catalog lease heartbeat failed")
                    return

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            provider = self.providers.get(claim["repository"].provider)
            repository = claim["repository"]
            commit = provider.head(repository)
            force = self.repository.one("jobs", claim["job"].id).force
            if commit == repository.lastCommit and not force:
                self.repository.finish(claim, commit=commit)
            else:
                snapshot = provider.snapshot(repository, commit, self.scanner.filenames)
                if snapshot.commit != commit:
                    raise DomainError(
                        "upstream_unavailable", "Provider returned a different commit"
                    )
                resources, warnings = self.scanner.scan(snapshot.files)
                services = resources.get("services", [])
                self.repository.finish(
                    claim, commit=commit, discovered=services, warnings=warnings
                )
        except DomainError as exc:
            self.repository.finish(claim, error=str(exc))
        except Exception:
            # Do not log arbitrary upstream exceptions: they may include auth headers.
            logger.error("Catalog sync failed unexpectedly for job %s", claim["job"].id)
            self.repository.finish(claim, error="Repository synchronization failed")
        finally:
            stopped.set()
            thread.join(timeout=2)
        return True
