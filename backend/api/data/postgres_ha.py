"""Explicit adoption after an offline retained control PostgreSQL HA move."""

from fastapi import APIRouter, Request, HTTPException
from platform_backend.modules.data.postgres_ha import RetainedPostgresHA, adopt
from .routers import Key, Revision


def create_router(service):
    router = APIRouter(tags=['data-infrastructure'])

    @router.post('/data-clusters/{id}/adopt-retained-postgres-ha')
    def adoption(id: str, body: RetainedPostgresHA, request: Request, key: Key, revision: Revision):
        if body.clusterId != id or body.clusterRevision != revision:
            raise HTTPException(422, 'Path, If-Match and frozen cluster revision must agree')
        return adopt(service, request.state.principal, body, key)

    return router
