import re

from ...infrastructure.errors import AgentError
from ..executor import Command, ServiceAction, TaskExecutor


class ManageServiceTask:
    def __init__(self, executor: TaskExecutor):
        self.executor = executor

    async def execute(self, request: ServiceAction, identity: str | None = None):
        allowed = self.executor.settings.allowed_services
        if identity not in allowed or not re.fullmatch("[a-zA-Z0-9_.@-]+", identity):
            raise AgentError(403, "Service not allowlisted")
        return self.executor.submit(
            Command(
                commandId=request.commandId,
                argv=["systemctl", request.action, identity],
                timeoutSeconds=request.timeoutSeconds,
            )
        )
