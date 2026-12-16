import asyncio

from fastapi import WebSocket

from ..infrastructure.process import PtySession


def install_terminal_route(app, token_state, settings):
    @app.websocket("/v1/terminal")
    async def terminal(ws: WebSocket):
        authorization = ws.headers.get("authorization", "")
        origins = settings.allowed_origins
        origin = ws.headers.get("origin")
        if (
            not authorization.startswith("Bearer ")
            or not token_state.verify(authorization.removeprefix("Bearer "))
            or (origin and origin not in origins)
        ):
            await ws.close(code=1008)
            return
        if not settings.terminal_enabled:
            await ws.close(code=1008)
            return
        session = PtySession(settings.process_environment)
        await ws.accept()
        try:
            await session.start()

            async def output():
                while True:
                    data = await session.read()
                    if not data:
                        return
                    await ws.send_json(
                        {"type": "output", "data": data.decode("utf-8", "replace")}
                    )

            async def input_stream():
                while True:
                    message = await ws.receive_json()
                    if message.get("type") == "input":
                        value = message.get("data", "")
                        if not isinstance(value, str) or len(value) > 8192:
                            return
                        session.write(value)
                    elif message.get("type") == "resize":
                        rows, cols = (
                            message.get("rows", 24),
                            message.get("columns", 80),
                        )
                        if (
                            type(rows) is not int
                            or type(cols) is not int
                            or (not (1 <= rows <= 500 and 1 <= cols <= 500))
                        ):
                            return
                        session.resize(rows, cols)

            async def revoked():
                while not token_state.read()["revoked"]:
                    await asyncio.sleep(0.25)

            watcher = asyncio.create_task(revoked())
            reader = asyncio.create_task(output())
            writer = asyncio.create_task(input_stream())
            done, pending = await asyncio.wait(
                [reader, writer, watcher],
                timeout=300,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(reader, writer, watcher, return_exceptions=True)
        finally:
            await session.close()
            try:
                await ws.close()
            except RuntimeError:
                pass
