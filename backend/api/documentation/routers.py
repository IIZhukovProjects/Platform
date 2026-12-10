from fastapi import APIRouter, Request, Response
from platform_backend.modules.documentation.models import Build, Source, SourceInput

from .requests import DeleteSource, UpdateSource


def create_router(service):
    router = APIRouter(prefix="/api/v1/documentation", tags=["documentation"])

    @router.get("/sources", response_model=list[Source])
    def sources(request: Request):
        return service.list(request.state.principal)

    @router.post("/sources", response_model=Source, status_code=201)
    def create(body: SourceInput, request: Request):
        return service.configure(request.state.principal, body)

    @router.get("/sources/{id}", response_model=Source)
    def source(id: str, request: Request):
        return service.get(request.state.principal, id)

    @router.get('/sources/{id}/reader')
    def reader(id: str, request: Request, pageId: str | None = None):
        return service.reader(request.state.principal, id, pageId)

    @router.put("/sources/{id}", response_model=Source)
    def configure(id: str, body: UpdateSource, request: Request):
        return service.configure(
            request.state.principal, body.source, id, body.revision
        )

    @router.post("/sources/{id}/builds", response_model=Build, status_code=202)
    def build(id: str, request: Request):
        return service.request_build(request.state.principal, id)

    @router.post("/sources/{id}/ci-builds", response_model=Build, status_code=202)
    def ci_build(id: str, request: Request):
        return service.request_ci_build(id, request.state.documentation_ci)

    @router.get("/sources/{id}/ci-builds/{build_id}")
    def ci_status(id: str, build_id: str, request: Request):
        return service.ci_status(id, build_id, request.state.documentation_ci)

    @router.delete("/sources/{id}", status_code=204)
    def remove(id: str, body: DeleteSource, request: Request):
        service.remove(request.state.principal, id, body.revision)
        return Response(status_code=204)

    @router.get("/sources/{id}/builds", response_model=list[Build])
    def history(id: str, request: Request):
        return service.history(request.state.principal, id)

    @router.get("/sources/{id}/navigation", response_model=Build)
    def navigation(id: str, request: Request, buildId: str | None = None):
        return service.published(request.state.principal, id, buildId)

    @router.get("/sources/{id}/pages/{page_id}")
    def page(id: str, page_id: str, request: Request, buildId: str | None = None):
        return service.page(request.state.principal, id, page_id, buildId)

    @router.get("/sources/{id}/builds/{build_id}/assets/{asset_id}")
    def asset(id: str, build_id: str, asset_id: str, request: Request):
        content, media = service.asset(request.state.principal, id, build_id, asset_id)
        return Response(
            content,
            media_type=media,
            headers={
                "Content-Security-Policy": "default-src 'none'; sandbox",
                "Cache-Control": "private, no-store",
            },
        )

    @router.get("/sources/{id}/workflow")
    def workflow(id: str, request: Request):
        source = service.get(request.state.principal, id, "documentation.manage")
        from platform_backend.infrastructure.documentation_workflow import workflow_yaml

        return {
            "filename": ".github/workflows/platform-docs.yml",
            "content": workflow_yaml(
                source, service.oidc.audience.removesuffix("/api/v1/documentation")
            ),
        }

    return router
