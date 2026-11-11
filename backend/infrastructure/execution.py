"""Execution guard propagated within one worker operation, never into HTTP requests."""

from contextvars import ContextVar
from contextlib import contextmanager
from typing import Protocol


class LeaseLost(RuntimeError):
    pass


class ReceiptWaitExpired(RuntimeError):
    pass


class ExecutionGuard(Protocol):
    def check(self, connection=None) -> None: ...


_current: ContextVar[ExecutionGuard | None] = ContextVar(
    "execution_guard", default=None
)


def checkpoint(connection=None):
    guard = _current.get()
    if guard is not None:
        guard.check(connection)


@contextmanager
def guarded(guard):
    token = _current.set(guard)
    try:
        yield guard
    finally:
        _current.reset(token)
