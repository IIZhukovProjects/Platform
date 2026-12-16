from .executor import Command, TaskExecutor


class RunCommandTask:
    def __init__(self, executor: TaskExecutor):
        self.executor = executor

    async def execute(self, request: Command, identity: str | None = None):
        return self.executor.submit(request)
