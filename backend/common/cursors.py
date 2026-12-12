"""Authenticated, purpose-bound cursors; never substitute for current authorization."""

import hashlib
import json
import time
from cryptography.fernet import InvalidToken
from platform_backend.common.errors import DomainError

MAX_CURSOR_LENGTH = 8192


def fingerprint(value):
    try:
        raw = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    except (ValueError, TypeError):
        raise DomainError('invalid_input', 'Invalid pagination context') from None
    return hashlib.sha256(raw).hexdigest()


def principal_scope(principal):
    """Current grants/session, not an authorization cached inside a cursor."""
    if principal is None:
        return None
    return fingerprint({
        'id': principal.user_id,
        'admin': principal.admin,
        'session': principal.session_id,
        'grants': sorted(
            (scope, project or '', sorted(actions))
            for scope, project, actions in principal.grants
        ),
    })


class CursorCodec:
    def __init__(self, encrypt, decrypt, *, clock=time.time, lifetime=3600):
        self.encrypt = encrypt
        self.decrypt = decrypt
        self.clock = clock
        self.lifetime = lifetime

    def encode(self, purpose, context, position):
        return self.encrypt({
            'purpose': 'pagination:' + purpose,
            'version': 1,
            'context': fingerprint(context),
            'expires': int(self.clock()) + self.lifetime,
            'position': position,
        })

    def decode(self, token, purpose, context):
        context_hash = fingerprint(context)
        try:
            if not isinstance(token, str) or not 1 <= len(token) <= MAX_CURSOR_LENGTH:
                raise ValueError()
            value = self.decrypt(token)
        except (InvalidToken, ValueError):
            raise DomainError('invalid_input', 'Invalid or expired cursor; reload the list') from None
        if (
            not isinstance(value, dict)
            or value.get('purpose') != 'pagination:' + purpose
            or value.get('version') != 1
            or value.get('context') != context_hash
            or type(value.get('expires')) is not int
            or value['expires'] <= self.clock()
            or not isinstance(value.get('position'), dict)
        ):
            raise DomainError('invalid_input', 'Invalid or expired cursor; reload the list')
        return value['position']
