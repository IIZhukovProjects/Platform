"""Disposable shared cache; persistent storage remains authoritative."""

from typing import Protocol


class CacheUnavailable(Exception):
    """A cache operation failed; callers should use authoritative storage."""


class Cache(Protocol):
    def get(self, key: str) -> bytes | None: ...
    def set(self, key: str, value: bytes, ttl_seconds: int) -> None: ...
    def delete(self, key: str) -> None: ...
    def close(self) -> None: ...


class NullCache:
    enabled = False

    def __init__(self, disabled_reason='disabled'):
        # Fixed, non-sensitive diagnostic code; never a configuration value.
        self.disabled_reason = disabled_reason

    def get(self, key: str) -> bytes | None:
        return None

    def set(self, key: str, value: bytes, ttl_seconds: int) -> None:
        pass

    def delete(self, key: str) -> None:
        pass

    def close(self) -> None:
        pass
