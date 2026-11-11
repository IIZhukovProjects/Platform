"""Versioned salted scrypt hashes; passwords and invitation secrets are never stored."""

import hashlib
import hmac
import secrets
import getpass

N, R, P = 32768, 8, 3


def password_hash(password):
    if not 12 <= len(password) <= 128:
        raise ValueError("Password must contain 12 to 128 characters")
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(
        password.encode(),
        salt=bytes.fromhex(salt),
        n=N,
        r=R,
        p=P,
        maxmem=64 * 1024 * 1024,
    ).hex()
    return f"scrypt${N}${R}${P}${salt}${digest}"


def verify_password(password, encoded):
    try:
        algorithm, n, r, p, salt, digest = encoded.split("$")
        if (
            algorithm != "scrypt"
            or (int(n), int(r), int(p)) != (N, R, P)
            or len(password) > 128
        ):
            return False
        actual = hashlib.scrypt(
            password.encode(),
            salt=bytes.fromhex(salt),
            n=N,
            r=R,
            p=P,
            maxmem=64 * 1024 * 1024,
        ).hex()
        return hmac.compare_digest(actual, digest)
    except (ValueError, TypeError, AttributeError):
        return False


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


if __name__ == "__main__":
    print(password_hash(getpass.getpass("Password (12–128 characters): ")))
