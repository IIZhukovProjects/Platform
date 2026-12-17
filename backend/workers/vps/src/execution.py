"""Lease checks before each new external effect and database mutation."""

import threading

from platform_backend.infrastructure.execution import LeaseLost


class JobExecution:
    def __init__(self, store, job):
        self.store, self.job = store, job
        self.lost = threading.Event()

    def check(self, connection=None):
        try:
            valid = not self.lost.is_set() and self.store.owns_lease(
                self.job, connection
            )
        except Exception:
            self.lost.set()
            raise LeaseLost("Cannot verify operation ownership") from None
        if not valid:
            self.lost.set()
            raise LeaseLost("Worker no longer owns this operation")
