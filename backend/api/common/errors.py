from fastapi import HTTPException
from platform_backend.common.errors import ResourceNotFound


def resource_or_404(action, *args):
    try:
        return action(*args)
    except ResourceNotFound as exc:
        raise HTTPException(404, "Resource not found in this context") from exc
