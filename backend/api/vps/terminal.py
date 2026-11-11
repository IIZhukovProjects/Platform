"""One-use browser grants and bounded WebSocket forwarding to private VPS agents.

No PTY output is persisted. Browser grants and lifecycle metadata live encrypted in
PostgreSQL settings; a compare-and-swap prevents two replicas claiming one session.
"""

from __future__ import annotations
from platform_backend.modules.vps import service
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.vps.terminal import upstream_connect, upstream_url
from platform_backend.api.vps.requests import TerminalInput
import asyncio
import anyio
import json
from datetime import datetime, timezone
from fastapi import Depends, HTTPException, WebSocket, WebSocketDisconnect, Request
from fastapi.responses import JSONResponse, Response
from platform_backend.modules.vps.repository import identifier, settings


def stamp(value):
    return (
        datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
        if value is not None
        else None
    )


def public_session(value):
    identity = value["id"]
    return {
        "id": identity,
        "vpsId": value["vpsId"],
        "userId": value.get("userId", "service:control"),
        "status": value["status"],
        "websocketPath": "/api/v1/terminal-sessions/" + identity + "/stream",
        "expiresAt": stamp(value["activeUntil"] or value["connectUntil"]),
        "createdAt": stamp(value["createdAt"]),
        "startedAt": stamp(value.get("startedAt")),
        "finishedAt": stamp(value.get("finishedAt")),
        "recordingEnabled": False,
        "error": None,
    }


def envelope(value, token=None):
    identity = value["id"]
    response = {
        "data": {"type": "terminalSession", "id": identity},
        "entities": {"terminalSessions": {identity: public_session(value)}},
        "meta": {"mock": False, "requestId": identifier("req")},
    }
    if token is not None:
        response["connectToken"] = token
    return response


def install_terminal_routes(app, store, auth):
    dependencies = [Depends(auth)]
    config = getattr(app.state, "config", store.config)

    def owner(request, value):
        principal = getattr(request.state, "principal", None)
        if (
            principal
            and value.get("userId", "service:control") != principal.user_id
            and not principal.admin
        ):
            raise DomainError("forbidden", "Terminal session belongs to another user")

    @app.post(
        "/api/v1/terminal-sessions", dependencies=dependencies, tags=["real-terminal"]
    )
    def create_terminal(body: TerminalInput, request: Request):
        value, token = service.create_terminal(
            store,
            body.vpsId,
            body.columns,
            body.rows,
            getattr(
                getattr(request.state, "principal", None), "user_id", "service:control"
            ),
        )
        return JSONResponse(
            envelope(value, token),
            status_code=201,
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    @app.get(
        "/api/v1/terminal-sessions/{id}",
        dependencies=dependencies,
        tags=["real-terminal"],
    )
    def get_terminal(id: str, request: Request):
        _, value = service.read_terminal(store, id)
        owner(request, value)
        return JSONResponse(envelope(value), headers={"Cache-Control": "no-store"})

    @app.delete(
        "/api/v1/terminal-sessions/{id}",
        dependencies=dependencies,
        tags=["real-terminal"],
    )
    def delete_terminal(id: str, request: Request):
        _, value = service.read_terminal(store, id)
        owner(request, value)
        service.revoke_terminal(store, id)
        return Response(status_code=204)

    @app.websocket("/api/v1/terminal-sessions/{id}/stream")
    async def terminal(socket: WebSocket, id: str):
        origins = config.origins
        if socket.headers.get("origin") not in origins:
            await socket.close(code=1008)
            return
        await socket.accept()
        claimed = False
        tasks = []
        try:
            frame = await asyncio.wait_for(socket.receive_text(), timeout=5)
            if len(frame.encode()) > 4096:
                raise ValueError("Authentication frame too large")
            message = json.loads(frame)
            token = message.get("token")
            if (
                message.get("type") != "authenticate"
                or not isinstance(token, str)
                or len(token) > 256
            ):
                raise ValueError("Authentication required")
            value = service.claim_terminal(store, id, token)
            claimed = True

            def check_user():
                if value.get("userId", "service:control") != "service:control":
                    principal = app.state.identity.sessions.authenticate(
                        socket.cookies.get("platform_session", "")
                    )
                    if principal.user_id != value["userId"]:
                        raise DomainError(
                            "forbidden", "Terminal belongs to another user"
                        )
                    principal.require("terminal.create")

            await anyio.to_thread.run_sync(check_user)
            agent_url, agent_token = service.terminal_credentials(store, value)
            from platform_backend.infrastructure.vps.endpoints import resolver_scope

            def resolve_uri():
                with resolver_scope(getattr(app.state, "agent_resolver", None)):
                    return upstream_url(agent_url)

            uri = await anyio.to_thread.run_sync(resolve_uri)
            async with upstream_connect(uri, agent_token) as upstream:
                await upstream.send(
                    json.dumps(
                        {
                            "type": "resize",
                            "columns": value["columns"],
                            "rows": value["rows"],
                        }
                    )
                )
                await socket.send_json({"type": "ready", "sessionId": id})

                async def browser_input():
                    while True:
                        raw = await socket.receive_text()
                        if len(raw.encode()) > 16384:
                            raise ValueError("Frame too large")
                        message = json.loads(raw)
                        if message.get("type") == "input":
                            if (
                                not isinstance(message.get("data"), str)
                                or len(message["data"].encode()) > 8192
                            ):
                                raise ValueError("Input too large")
                        elif message.get("type") == "resize":
                            if any(
                                (
                                    type(message.get(k)) is not int
                                    or not 1 <= message[k] <= 500
                                    for k in ("rows", "columns")
                                )
                            ):
                                raise ValueError("Invalid dimensions")
                        else:
                            raise ValueError("Unsupported frame")
                        await anyio.to_thread.run_sync(check_user)
                        await upstream.send(json.dumps(message))

                async def agent_output():
                    async for raw in upstream:
                        if not isinstance(raw, str) or len(raw.encode()) > 16384:
                            raise ValueError("Agent frame too large")
                        message = json.loads(raw)
                        if message.get("type") not in ("output", "closed"):
                            raise ValueError("Unsupported agent frame")
                        await socket.send_json(message)
                        if message["type"] == "closed":
                            return

                async def lifecycle():
                    while True:
                        await asyncio.sleep(0.25)
                        await anyio.to_thread.run_sync(check_user)
                        if not await anyio.to_thread.run_sync(
                            service.terminal_active, store, id, value
                        ):
                            return

                tasks = [
                    asyncio.create_task(browser_input()),
                    asyncio.create_task(agent_output()),
                    asyncio.create_task(lifecycle()),
                ]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (
            WebSocketDisconnect,
            asyncio.TimeoutError,
            ValueError,
            HTTPException,
            DomainError,
        ):
            pass
        except Exception:
            pass
        finally:
            with anyio.CancelScope(shield=True):
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                if claimed:
                    service.close_terminal(store, id)
                try:
                    await socket.close(code=1000 if claimed else 1008)
                except RuntimeError:
                    pass
