"""Internal SQL keyset pagination; returns primitive records and cursor metadata."""
import math
from sqlalchemy import and_, or_
from platform_backend.common.errors import DomainError
from platform_backend.common.cursors import CursorCodec


def keyset_page(
    store, query, created_column, id_column, filters, cursor, limit, *, purpose, scope=None,
):
    codec = CursorCodec(store.encrypt, store.decrypt)
    context = {"filters": filters, "scope": scope}
    if type(limit) is not int or limit < 1:
        raise DomainError("invalid_input", "Invalid page size")
    if cursor:
        point = codec.decode(cursor, purpose, context)
        if (
            set(point) != {"at", "id"}
            or type(point["at"]) not in (int, float)
            or not math.isfinite(point["at"])
            or not isinstance(point["id"], str)
        ):
            raise DomainError("invalid_input", "Invalid cursor for these filters")
        query = query.where(
            or_(
                created_column < point["at"],
                and_(created_column == point["at"], id_column < point["id"]),
            )
        )
    query = query.order_by(created_column.desc(), id_column.desc()).limit(limit + 1)
    with store.engine.connect() as connection:
        rows = [dict(row) for row in connection.execute(query).mappings()]
    more = len(rows) > limit
    page = rows[:limit]
    next_cursor = None
    if more:
        last = page[-1]
        next_cursor = codec.encode(purpose, context, {"at": last["created_at"], "id": last["id"]})
    return page, {"nextCursor": next_cursor, "hasMore": more, "total": None}
