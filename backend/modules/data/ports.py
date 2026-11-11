"""One native database interface; separate implementations can serve new engines."""

from threading import Event
from typing import Protocol

from .models import Connection, Resource


class DataBrowser(Protocol):
    def execute(
        self,
        connection: Connection,
        resource: Resource,
        credential: str,
        action: str,
        request: dict,
        cancelled: Event,
    ) -> dict: ...


class BackupStorage(Protocol):
    """Opaque encrypted chunks; the manifest is published after verification."""

    def upload(self, target, backup: str, index: int, data: bytes) -> None: ...
    def publish(self, target, backup: str, chunks: list[dict]) -> None: ...
    def read(self, target, backup: str, index: int) -> bytes: ...
    def remove(self, target, backup: str) -> None: ...
