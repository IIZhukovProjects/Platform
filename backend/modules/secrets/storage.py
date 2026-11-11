"""Authenticated encryption interface; values are bound to secret ID and version."""

from typing import Protocol


class SecretStorage(Protocol):
    active_key: str

    def encrypt(self, secret_id: str, version: int, value: str) -> tuple[str, str]: ...
    def decrypt(
        self, secret_id: str, version: int, key_id: str, ciphertext: str
    ) -> str: ...
