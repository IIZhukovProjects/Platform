"""The production WebSocket frame protocol with synthetic echo instead of a PTY."""

import asyncio
import json
import anyio
from fastapi import WebSocket, WebSocketDisconnect
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps import service


def endpoint(app, runtime):
    async def stream(socket: WebSocket, id: str):
        if socket.headers.get("origin") not in runtime.settings.origins:
            await socket.close(code=1008)
            return
        await socket.accept()
        claimed = False
        try:
            raw = await asyncio.wait_for(socket.receive_text(), timeout=5)
            if len(raw.encode()) > 4096:
                raise ValueError("Authentication frame too large")
            auth = json.loads(raw)
            if (
                auth.get("type") != "authenticate"
                or not isinstance(auth.get("token"), str)
                or len(auth["token"]) > 256
            ):
                raise ValueError("Authentication required")
            value = await anyio.to_thread.run_sync(
                service.claim_terminal, runtime.store, id, auth["token"]
            )
            claimed = True

            def validate():
                principal = app.state.identity.sessions.authenticate(
                    socket.cookies.get("platform_session", "")
                )
                if principal.user_id != value.get("userId"):
                    raise ValueError("Terminal owner mismatch")
                principal.require("terminal.create")
                return service.terminal_active(runtime.store, id, value)

            if not await anyio.to_thread.run_sync(validate):
                raise ValueError("Terminal closed")
            await socket.send_json({"type": "ready", "sessionId": id})
            await socket.send_json(
                {
                    "type": "output",
                    "data": "[mock] Синтетический терминал: ввод отображается, команды не исполняются.\r\n",
                }
            )
            while await anyio.to_thread.run_sync(validate):
                try:
                    raw = await asyncio.wait_for(socket.receive_text(), timeout=0.25)
                except asyncio.TimeoutError:
                    continue
                if len(raw.encode()) > 16384:
                    raise ValueError("Frame too large")
                message = json.loads(raw)
                if (
                    message.get("type") == "input"
                    and isinstance(message.get("data"), str)
                    and len(message["data"].encode()) <= 8192
                ):
                    await socket.send_json({"type": "output", "data": message["data"]})
                elif message.get("type") == "resize" and all(
                    type(message.get(k)) is int and 1 <= message[k] <= 500
                    for k in ("rows", "columns")
                ):
                    pass
                else:
                    raise ValueError("Unsupported terminal frame")
        except (WebSocketDisconnect, ValueError, DomainError, asyncio.TimeoutError):
            pass
        finally:
            with anyio.CancelScope(shield=True):
                if claimed:
                    await anyio.to_thread.run_sync(
                        service.close_terminal, runtime.store, id
                    )
                try:
                    await socket.close(code=1000 if claimed else 1008)
                except RuntimeError:
                    pass

    return stream
