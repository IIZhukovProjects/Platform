import asyncio
import hashlib

from ...infrastructure.errors import AgentError
from ...infrastructure.process import ProcessRunner
from ...modules.identity import TokenState


class RestartAgentTask:
    def __init__(self, state: TokenState, runner: ProcessRunner):
        self.runner = runner
        self.state = state

    async def execute(self, request, identity: str | None = None):
        def record(value):
            old = value["restarts"].get(request.commandId)
            if old:
                return old
            result = {
                "commandId": request.commandId,
                "status": "scheduling",
                "previousBootId": self.state.boot_id,
                "unit": "platform-agent-restart-"
                + hashlib.sha256(request.commandId.encode()).hexdigest()[:16],
            }
            value["restarts"][request.commandId] = result
            return result

        result = self.state.change(record)
        if result["previousBootId"] != self.state.boot_id:
            result["status"] = "observed"

            def observed(value):
                value["restarts"][request.commandId] = result

            self.state.change(observed)
            return result
        if result["status"] in ("queued", "observed"):
            return result
        process = None
        try:
            process = await self.runner.spawn(
                "systemd-run",
                "--unit",
                result["unit"],
                "--on-active=2s",
                "--collect",
                "/bin/systemctl",
                "restart",
                "platform-agent",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(process.wait(), 10)
            if process.returncode != 0:
                raise AgentError(
                    503,
                    "Supervisor did not accept restart; reconcile unit before retry",
                )
        except (OSError, asyncio.TimeoutError):
            if process and process.returncode is None:
                process.kill()
                await process.wait()
            raise AgentError(503, "Restart supervisor is unavailable")
        result["status"] = "queued"

        def mark(value):
            value["restarts"][request.commandId] = result

        self.state.change(mark)
        return result
