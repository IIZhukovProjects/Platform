import fcntl
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from .api.platform import NetworkBoundary, install_platform_routes, platform_auth
from .api.routers import (
    install_error_handler,
    install_ingress_routes,
    install_routes,
)
from .api.terminal import install_terminal_route
from .api.telemetry import TraceDestinations
from .infrastructure.tracing import Tracing, TraceMiddleware
from .infrastructure.process import LocalProcessRunner
from .infrastructure.storage import Receipts
from .infrastructure.software_gate import SoftwareWriterGate
from .modules.applications import ApplicationManager
from .modules.configuration import HostConfigurator
from .modules.identity import VERSION, TokenState
from .modules.inventory import Inventory
from .settings import Settings
from .tasks.configure_host import ConfigureHostTask
from .tasks.detach_agent import DetachAgentTask
from .tasks.executor import TaskExecutor
from .tasks.manage_service import ManageServiceTask
from .tasks.restart_agent import RestartAgentTask
from .tasks.run_command import RunCommandTask
from .tasks.stop_application import StopApplicationTask


def create_app(
    state_dir: str | Path | None = None,
    token: str | None = None,
    *,
    settings: Settings | None = None,
):
    settings = settings or Settings.load(state_dir, token)
    receipts = Receipts(settings.state_dir)
    identity = TokenState(receipts.root, settings.token)
    runner = LocalProcessRunner(settings)
    executor = TaskExecutor(receipts, runner, settings)
    applications = ApplicationManager(receipts, runner)
    destinations = TraceDestinations()
    tracing = Tracing("platform-agent", destinations, settings.private_ip)

    @asynccontextmanager
    async def lifespan(app):
        owner_file = open(receipts.root / "owner.lock", "a")
        try:
            fcntl.flock(owner_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            owner_file.close()
            raise RuntimeError("Another agent owns this state directory")
        receipts.recover()
        try:
            yield
        finally:
            await executor.cancel_all()
            tracing.close()
            if hasattr(app.state,"data_runtime"):
                app.state.data_runtime.close()
            owner_file.close()

    app = FastAPI(title="Platform VPS Agent", version=VERSION, lifespan=lifespan)
    app.state.receipts = receipts
    app.state.token_state = identity

    app.add_middleware(SoftwareWriterGate, root=receipts.root)
    app.add_middleware(NetworkBoundary, settings=settings)
    configurator = HostConfigurator(receipts.root, settings=settings)
    install_error_handler(app)

    auth = platform_auth(identity)
    app.state.trace_destinations = destinations
    destinations.install(app, auth, settings)
    install_platform_routes(
        app,
        identity,
        auth,
        RestartAgentTask(identity, runner),
        DetachAgentTask(identity, runner, executor.cancel_all),
        executor.cancel_all,
    )
    install_routes(
        app,
        auth,
        receipts=receipts,
        configurator=configurator,
        executor=executor,
        inventory=Inventory(receipts, identity, runner, configurator),
        applications=applications,
        run_command=RunCommandTask(executor),
        configure_host=ConfigureHostTask(executor),
        stop_application=StopApplicationTask(executor, applications),
        manage_service=ManageServiceTask(executor),
    )
    if settings.private_ip:
        install_ingress_routes(
            app,
            auth,
            state_dir=receipts.root,
            private_ip=settings.private_ip,
            config_path=settings.ingress_config,
        )
    from .tasks.data_runtime import install_data_routes
    install_data_routes(app, auth, settings)
    from .api.public_proxy import install_routes as install_public_proxy_routes
    install_public_proxy_routes(app, auth, app.state.data_runtime)
    install_terminal_route(app, identity, settings)
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse
    previous=app.exception_handlers[RequestValidationError]
    @app.exception_handler(RequestValidationError)
    async def data_validation(request,exc):
        if not (request.url.path.startswith("/v1/data/") or request.url.path == "/v1/telemetry/traces"): return await previous(request,exc)
        return JSONResponse({"detail":[{"loc":e["loc"],"type":e["type"],"msg":e["msg"]} for e in exc.errors()]},status_code=422)
    app.add_middleware(TraceMiddleware, runtime=tracing, only_propagated=True)
    return app
