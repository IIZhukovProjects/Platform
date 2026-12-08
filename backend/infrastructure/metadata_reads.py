"""Request-local metadata reuse inside one already-frozen transaction.

No keys, probe results, sessions, grants or authorization decisions live here.
Only repository callers opt in for their raw metadata reads. A new transaction,
savepoint, raw SQL or DML invalidates reuse; nothing survives pool checkout.
"""
from contextlib import contextmanager
from copy import deepcopy
from sqlalchemy import event
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import TextClause
from .database import authority_is_read

_KEY = 'platform_frozen_metadata_reads'


def metadata_read(connection, key, read):
    scope = connection.info.get(_KEY)
    if scope is None:
        return read()
    root, values = scope
    if (connection.get_transaction() is not root or not root.is_active
            or connection.get_nested_transaction() is not None):
        values.clear()
        return read()
    if key not in values:
        values[key] = deepcopy(read())
    return deepcopy(values[key])


@contextmanager
def metadata_reads(connection, *, snapshot=False):
    root = connection.get_transaction()
    if root is None or not root.is_active or connection.get_nested_transaction() is not None:
        raise ValueError('Frozen metadata requires an active root transaction')
    if not snapshot:
        if not authority_is_read(connection):
            raise ValueError('Frozen metadata requires shared authority')
        if connection.dialect.name == 'postgresql':
            locks = connection.info.get('platform_authority_locks')
            if not locks or locks[0]() is not root or not {721430, 721411} <= locks[1].keys():
                raise ValueError('Network and catalog barriers must be acquired first')
    prior = connection.info.get(_KEY)
    if prior is not None and prior[0] is root:
        yield
        return
    values = {}
    scope = (root, values)
    connection.info[_KEY] = scope

    def invalidate(c, cursor, statement, parameters, context, many):
        compiled = getattr(context, 'compiled', None)
        clause = getattr(compiled, 'statement', None)
        if (clause is None or not getattr(clause, 'is_select', False)
                or any(isinstance(n, TextClause) or getattr(n, 'is_dml', False)
                       for n in visitors.iterate(clause))):
            values.clear()

    event.listen(connection, 'before_cursor_execute', invalidate)
    try:
        yield
    finally:
        event.remove(connection, 'before_cursor_execute', invalidate)
        values.clear()
        if connection.info.get(_KEY) is scope:
            if prior is None:
                connection.info.pop(_KEY, None)
            else:
                connection.info[_KEY] = prior
