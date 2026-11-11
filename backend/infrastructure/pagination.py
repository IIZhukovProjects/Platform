"""Internal SQL keyset pagination; returns primitive records and cursor metadata."""
import base64
import hashlib
import json
import math
from sqlalchemy import and_, or_
from platform_backend.common.errors import DomainError


def keyset_page(store, query, created_column, id_column, filters, cursor, limit):
    fingerprint = hashlib.sha256(
        json.dumps(filters, sort_keys=True).encode()
    ).hexdigest()
    if cursor:
        try:
            point = json.loads(base64.urlsafe_b64decode(cursor.encode()))
            if (
                point["filter"] != fingerprint
                or type(point["at"]) not in (int, float)
                or not math.isfinite(point["at"])
                or not isinstance(point["id"], str)
            ):
                raise ValueError()
            query = query.where(
                or_(
                    created_column < point["at"],
                    and_(created_column == point["at"], id_column < point["id"]),
                )
            )
        except (ValueError, KeyError, TypeError, UnicodeError):
            raise DomainError(
                "invalid_input", "Invalid cursor for these filters"
            ) from None
    query = query.order_by(created_column.desc(), id_column.desc()).limit(limit + 1)
    with store.engine.connect() as connection:
        rows = [dict(row) for row in connection.execute(query).mappings()]
    more = len(rows) > limit
    page = rows[:limit]
    next_cursor = None
    if more:
        last = page[-1]
        next_cursor = base64.urlsafe_b64encode(
            json.dumps(
                {"at": last["created_at"], "id": last["id"], "filter": fingerprint}
            ).encode()
        ).decode()
    return page, {"nextCursor": next_cursor, "hasMore": more, "total": None}
