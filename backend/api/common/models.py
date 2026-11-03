"""HTTP pagination and normalized resource references."""
from platform_backend.common.models import Model

class Page(Model):
    nextCursor: str | None
    hasMore: bool
    total: int | None = None

class Reference(Model):
    type: str
    id: str
