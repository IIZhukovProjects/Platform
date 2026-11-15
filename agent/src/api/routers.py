from fastapi import Depends, Query, Request
from fastapi.responses import JSONResponse

from ..infrastructure.errors import AgentError
from ..modules.ingress import IngressManager
from ..tasks.configure_host import ApplyConfiguration
from ..tasks.executor import Action, Command, ServiceAction, TaskHandler


def install_routes(
    app,
    auth,
    *,
    receipts,
    configurator,
    executor,
    inventory,
    applications,
    run_command: TaskHandler[Command],
    configure_host: TaskHandler[ApplyConfiguration],
    stop_application: TaskHandler[Action],
    manage_service: TaskHandler[ServiceAction],
):
    @app.get("/v1/configuration", dependencies=[Depends(auth)])
    async def configuration_status():
        return configurator.status()

    @app.post("/v1/configurations/apply", status_code=202, dependencies=[Depends(auth)])
    async def apply_configuration(request: ApplyConfiguration):
        return await configure_host.execute(request)

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.get("/v1/system", dependencies=[Depends(auth)])
    async def system():
        return await inventory.system()

    @app.get("/v1/system/observation", dependencies=[Depends(auth)])
    async def observation():
        return {
            **(await inventory.system(compact=True)),
            "traceExpiresAt": app.state.trace_destinations.expires(),
        }

    @app.post("/v1/commands", status_code=202, dependencies=[Depends(auth)])
    async def execute(command: Command):
        return await run_command.execute(command)

    @app.get("/v1/commands/{identity}", dependencies=[Depends(auth)])
    async def status(identity: str):
        return receipts.public(identity)

    @app.get("/v1/commands/{identity}/logs", dependencies=[Depends(auth)])
    async def logs(
        identity: str,
        cursor: int = Query(0, ge=0),
        limit: int = Query(65536, ge=1, le=1048576),
    ):
        return await executor.logs(identity, cursor, limit)

    @app.post("/v1/commands/{identity}/cancel", dependencies=[Depends(auth)])
    async def cancel(identity: str):
        return await executor.cancel(identity)

    @app.get("/v1/projects/{identity}", dependencies=[Depends(auth)])
    async def read_project(identity: str):
        return await applications.read_project(identity)

    @app.get("/v1/projects", dependencies=[Depends(auth)])
    async def list_projects():
        return await applications.list_projects()

    @app.post(
        "/v1/projects/{identity}/down", status_code=202, dependencies=[Depends(auth)]
    )
    async def down(identity: str, request: Action):
        return await stop_application.execute(request, identity)

    @app.post(
        "/v1/services/{name}/actions", status_code=202, dependencies=[Depends(auth)]
    )
    async def service_action(name: str, request: ServiceAction):
        return await manage_service.execute(request, name)


def install_ingress_routes(
    app, auth, *, state_dir, private_ip, config_path=None, runner=None
):
    manager = IngressManager(
        state_dir, private_ip, config_path=config_path, runner=runner
    )

    @app.get("/v1/ingress/routes", dependencies=[Depends(auth)], tags=["ingress"])
    def list_routes():
        return manager.state()

    return manager


def install_error_handler(app):
    @app.exception_handler(AgentError)
    async def operation_error(request: Request, exc: AgentError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=exc.headers,
        )
