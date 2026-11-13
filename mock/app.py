"""Current production HTTP contracts over isolated synthetic data and agent adapters."""

from contextlib import asynccontextmanager
from dataclasses import replace
import os
import json
import httpx
from fastapi import Request
from fastapi.routing import APIWebSocketRoute
from starlette.concurrency import run_in_threadpool
from platform_backend.app import create_app as create_platform_app
from platform_backend.settings import Settings
from .runtime import Runtime
from .terminal import endpoint


def mock_observability_client(**_):
    def respond(request):
        path = request.url.path
        if path.startswith("/read/traces/"):
            return httpx.Response(404)
        if path in ("/read/metrics", "/read/metrics/range", "/read/logs"):
            kind = {
                "/read/metrics": "vector",
                "/read/metrics/range": "matrix",
                "/read/logs": "streams",
            }[path]
            return httpx.Response(200, json={
                "status": "success", "data": {"resultType": kind, "result": []},
            })
        return httpx.Response(404)
    return httpx.Client(transport=httpx.MockTransport(respond))


def create_app(*, delay=0.35, public_url=None, observability_client_factory=None):
    runtime = Runtime(delay=delay)
    if public_url is not None:
        public_url = Settings.load({"PLATFORM_PUBLIC_URL": public_url}).public_url
        runtime.settings = replace(
            runtime.settings,
            public_url=public_url,
            origins=runtime.settings.origins | {public_url},
        )
    app = create_platform_app(
        runtime.store,
        settings=runtime.settings,
        agent_connection_factory=runtime.connection,
        host_key_inspector=runtime.inspect_host_key,
        invitation_delivery=runtime.mailbox,
        observability_client_factory=observability_client_factory or mock_observability_client,
    )
    from .projects import install as install_projects
    install_projects(runtime)
    from .dynamic_config import install as install_dynamic_config

    install_dynamic_config(app.state.dynamic_config)
    from platform_backend.modules.identity.service import Principal
    from platform_backend.modules.secrets.models import Availability
    app.state.secrets.create(Principal("mock", True), "Example API token", "Synthetic value; shared between projects", [Availability(projectId="lectify"), Availability(projectId="prj_empty")], "mock-api-token-not-a-real-credential")
    from .data import install as install_data
    install_data(app, runtime)
    from .observability import install as install_observability
    install_observability(runtime)
    from .traffic import install as install_traffic
    install_traffic(runtime)
    from .documentation import install as install_documentation
    install_documentation(app, runtime)
    app.title = "Platform frontend mock"
    app.state.mock_runtime = runtime
    for index, route in enumerate(app.routes):
        if (
            isinstance(route, APIWebSocketRoute)
            and route.path == "/api/v1/terminal-sessions/{id}/stream"
        ):
            app.router.routes[index] = APIWebSocketRoute(
                route.path, endpoint(app, runtime), name=route.name
            )
    lifespan = app.router.lifespan_context
    runtime.lifespans = 0

    @asynccontextmanager
    async def mock_lifespan(app):
        with runtime.lock:
            runtime.lifespans += 1
        try:
            async with lifespan(app):
                yield
        finally:
            with runtime.lock:
                runtime.lifespans -= 1
                if runtime.lifespans == 0:
                    runtime.close()

    app.router.lifespan_context = mock_lifespan

    @app.get("/__mock__/inbox", include_in_schema=False)
    def inbox():
        return {"messages": list(runtime.mailbox.messages)}

    @app.middleware("http")
    async def simulate(request: Request, call_next):
        await run_in_threadpool(runtime.advance)
        await run_in_threadpool(runtime.observability_backups.tick)
        from platform_vps_worker.traffic import schedule_certificates
        from platform_backend.modules.traffic.repository import TrafficRepository
        await run_in_threadpool(schedule_certificates,runtime.store)
        await run_in_threadpool(TrafficRepository(runtime.store).schedule_observations)
        await run_in_threadpool(runtime.documentation_worker.tick)
        await run_in_threadpool(runtime.project_worker.tick)
        await run_in_threadpool(runtime.data_worker.tick)
        await run_in_threadpool(runtime.data_infra_worker.tick)
        response = await call_next(request)
        response.headers["X-Platform-Mock"] = "true"
        if response.status_code not in (
            204,
            304,
        ) and "application/json" in response.headers.get("content-type", ""):
            raw = b"".join([part async for part in response.body_iterator])
            data = json.loads(raw)
            if isinstance(data, dict):
                if isinstance(data.get("meta"), dict) and "mock" in data["meta"]:
                    data["meta"]["mock"] = True
                if request.url.path in ("/healthz", "/readyz"):
                    data["mode"] = "mock"
            raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()

            async def body():
                yield raw

            response.body_iterator = body()
            response.headers["content-length"] = str(len(raw))
        return response

    return app


app = create_app(
    public_url=os.environ.get("PLATFORM_MOCK_PUBLIC_URL", "http://localhost:8080")
)
