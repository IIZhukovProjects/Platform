"""Continuation for bounded PostgreSQL rows results."""

import math

from platform_backend.common.cursors import MAX_CURSOR_LENGTH, fingerprint, principal_scope
from platform_backend.common.errors import DomainError


def context(resource, connection, request):
    return {
        'resource': resource.id,
        'resourceRevision': resource.revision,
        'connection': connection.id,
        'connectionRevision': connection.revision,
        'selection': fingerprint({name: request[name] for name in ('schema', 'table', 'filters')}),
    }


def _key_value_supported(value):
    if isinstance(value, dict):
        return (
            set(value) == {'type', 'base64'}
            and value['type'] == 'bytes'
            and isinstance(value['base64'], str)
        )
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, (str, bool, int))


def _cursor_key_supported(key):
    return (
        isinstance(key, dict)
        and 1 <= len(key) <= 20
        and all(isinstance(name, str) and _key_value_supported(value) for name, value in key.items())
    )


def resume(codec, token, principal, binding):
    position = codec.decode(token, 'postgres.rows', {**binding, 'actor': principal_scope(principal)})
    if set(position) != {'key'} or not _cursor_key_supported(position['key']):
        raise DomainError('invalid_input', 'Unsupported row cursor key')
    return position['key']


def present(codec, principal, data, connection_context, offset, limit):
    """Derive continuation from the last row visible in the requested slice."""
    native = data['rows']
    selected = native[offset:offset + limit]
    next_offset = offset + len(selected) if offset + len(selected) < len(native) else None
    more = bool(data.get('truncated')) or next_offset is not None
    keys = data.get('primaryKey', [])
    positions = {column['name']: index for index, column in enumerate(data.get('columns', []))}
    next_key = None
    if more and selected and keys and all(key in positions for key in keys):
        next_key = {key: selected[-1][positions[key]] for key in keys}

    next_cursor = None
    mode, reason = 'keyset', None
    if not keys:
        mode, reason = 'unavailable', 'no_primary_key'
    elif more and next_key is None:
        mode, reason = 'unavailable', 'missing_page_boundary'
    elif next_key is not None and not _cursor_key_supported(next_key):
        # Older clients can still use a legacy key, e.g. a text-array PK.
        mode, reason = 'unavailable', 'unsupported_key_type'

    binding = connection_context.get('rows') if isinstance(connection_context, dict) else None
    if mode == 'keyset' and next_key is not None and binding is not None:
        # An authorized admin may read another actor's retained result. The next
        # request belongs to this current actor and rechecks every resource ACL.
        binding = {**binding, 'actor': principal_scope(principal)}
        token = codec.encode('postgres.rows', binding, {'key': next_key})
        if len(token) <= MAX_CURSOR_LENGTH:
            next_cursor = token
        else:
            reason = 'cursor_too_large'

    data.update(
        rows=selected,
        rowCount=len(selected),
        truncated=more,
        nextOffset=next_offset,
        nextKey=next_key,
        nextCursor=next_cursor,
        paginationMode=mode,
        paginationReason=reason,
    )
    return data
