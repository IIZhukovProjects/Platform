"""Versioned Fernet keyring loaded once at process startup."""

import json
from pathlib import Path
from cryptography.fernet import Fernet, InvalidToken
from platform_backend.common.errors import DomainError


class EncryptedSecretStorage:
    def __init__(self, settings, fallback_cipher=None):
        if settings.secret_keyring_file:
            config = json.loads(Path(settings.secret_keyring_file).read_text())
        elif fallback_cipher is not None:
            self.active_key = "platform-v1"
            self.keys = {self.active_key: fallback_cipher}
            return
        else:
            config = {
                "active": "platform-v1",
                "keys": {"platform-v1": settings.encryption_key},
            }
        self.active_key = config["active"]
        self.keys = {
            key: Fernet(value.encode()) for key, value in config["keys"].items()
        }
        if self.active_key not in self.keys:
            raise ValueError("Active secret encryption key is missing")

    def encrypt(self, secret_id, version, value):
        payload = json.dumps([secret_id, version, value]).encode()
        return self.active_key, self.keys[self.active_key].encrypt(payload).decode()

    def decrypt(self, secret_id, version, key_id, ciphertext):
        try:
            identity, number, value = json.loads(
                self.keys[key_id].decrypt(ciphertext.encode())
            )
            if identity != secret_id or number != version:
                raise ValueError("Invalid encryption context")
            return value
        except (KeyError, InvalidToken, ValueError, TypeError):
            raise DomainError(
                "unavailable", "Secret value cannot be decrypted"
            ) from None
