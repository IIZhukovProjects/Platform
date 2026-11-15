"""Dedicated origin for anonymous object downloads."""

from fastapi import APIRouter, Request
from fastapi.responses import Response

from platform_backend.infrastructure.data.public_s3 import OBJECT_PATH


def install(app, objects, hostname):
    router = APIRouter()

    @app.middleware("http")
    async def isolate_object_origin(request, call_next):
        if request.url.hostname == hostname and (
            request.method not in ("GET", "HEAD")
            or OBJECT_PATH.fullmatch(request.url.path) is None
        ):
            return Response(status_code=404)
        return await call_next(request)

    @router.api_route(
        "/{connection_id}/{bucket}/{key:path}",
        methods=["GET", "HEAD"],
        include_in_schema=False,
    )
    def read(request: Request, connection_id: str, bucket: str, key: str):
        if (
            request.url.hostname != hostname
            or OBJECT_PATH.fullmatch(request.url.path) is None
        ):
            return Response(status_code=404)
        return objects.read(
            connection_id, bucket, key, request.method, request.headers.get("range")
        )

    app.include_router(router)
