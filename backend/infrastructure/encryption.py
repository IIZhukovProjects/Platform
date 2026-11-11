"""Shared encrypted JSON storage primitives."""

import json
from cryptography.fernet import Fernet


def create_cipher(key=None):
    if not key:
        raise RuntimeError(
            "PLATFORM_ENCRYPTION_KEY is required; run scripts/init_local.py"
        )
    return Fernet(key.encode() if isinstance(key, str) else key)


def encrypt_json(cipher, value):
    return cipher.encrypt(json.dumps(value).encode()).decode()


def decrypt_json(cipher, value):
    return json.loads(cipher.decrypt(value.encode()))
