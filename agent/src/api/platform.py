from typing import Annotated

from fastapi import Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Action(Input):
    commandId: str = Field(pattern="^[a-zA-Z0-9_-]{1,100}$")


class Prepare(Input):
    rotationId: str = Field(pattern="^[a-zA-Z0-9_-]{1,100}$")
    newToken: SecretStr = Field(min_length=24, max_length=512)


class Commit(Input):
    rotationId: str = Field(pattern="^[a-zA-Z0-9_-]{1,100}$")


def platform_auth(state):
    async def auth(authorization: Annotated[str | None, Header()] = None):
        if (
            not authorization
            or not authorization.startswith("Bearer ")
            or (not state.verify(authorization.removeprefix("Bearer ")))
        ):
            raise HTTPException(
                401,
                "Agent authentication required",
                headers={"WWW-Authenticate": "Bearer"},
            )

    return auth


def install_platform_routes(app, state, auth, restart_task, detach_task, on_revoke):
    @app.get("/v1/identity", dependencies=[Depends(auth)])
    async def identity():
        return state.public()

    @app.post("/v1/lifecycle/credentials/prepare", dependencies=[Depends(auth)])
    async def prepare(body: Prepare):
        return state.prepare(body.rotationId, body.newToken.get_secret_value())

    @app.post("/v1/lifecycle/credentials/commit")
    async def commit(
        body: Commit, authorization: Annotated[str | None, Header()] = None
    ):
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "Bearer credential required")
        return state.commit(body.rotationId, authorization.removeprefix("Bearer "))

    @app.post("/v1/lifecycle/revoke", dependencies=[Depends(auth)])
    async def revoke(body: Action):
        result = state.revoke()
        if on_revoke:
            await on_revoke()
        return result

    @app.post("/v1/lifecycle/restart", status_code=202, dependencies=[Depends(auth)])
    async def restart(body: Action):
        return await restart_task.execute(body)

    @app.post("/v1/lifecycle/detach", dependencies=[Depends(auth)])
    async def detach(body: Action):
        return await detach_task.execute(body)


class NetworkBoundary:
    def __init__(self, app, settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            client = scope.get("client")
            if not client or not self.settings.allows_peer(client[0]):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    from fastapi.responses import JSONResponse

                    response = JSONResponse(
                        {
                            "detail": "Agent is accessible only from its management network"
                        },
                        status_code=403,
                    )
                    await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
