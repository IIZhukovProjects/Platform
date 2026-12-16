import asyncio
import hashlib

from ...infrastructure.errors import AgentError
from ...infrastructure.process import ProcessRunner
from ...modules.identity import TokenState


class DetachAgentTask:
    def __init__(self, state: TokenState, runner: ProcessRunner, on_revoke=None):
        self.runner = runner
        self.state = state
        self.on_revoke = on_revoke

    async def execute(self, request, identity: str | None = None):
        process = None
        try:
            unit = (
                "platform-agent-detach-"
                + hashlib.sha256(request.commandId.encode()).hexdigest()[:16]
            )
            process = await self.runner.spawn(
                "systemd-run",
                "--unit",
                unit,
                "--on-active=3s",
                "--collect",
                "/bin/systemctl",
                "disable",
                "--now",
                "platform-agent",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(process.wait(), 10)
            if process.returncode != 0:
                raise AgentError(503, "Detach supervisor did not accept operation")
        except (OSError, asyncio.TimeoutError):
            if process and process.returncode is None:
                process.kill()
                await process.wait()
            raise AgentError(503, "Detach supervisor unavailable")
        self.state.revoke()
        if self.on_revoke:
            await self.on_revoke()
        return {
            "commandId": request.commandId,
            "status": "scheduled",
            "revoked": True,
            "networkRetained": True,
        }
