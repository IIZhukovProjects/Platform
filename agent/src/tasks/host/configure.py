import hashlib
import json
import sys

from pydantic import Field

from ...infrastructure.system import System
from ...modules.configuration import HostConfiguration
from ..executor import Command, Input, TaskExecutor


class ApplyConfiguration(Input):
    commandId: str = Field(pattern="^[a-zA-Z0-9_-]{1,100}$")
    configuration: HostConfiguration


class ConfigureHostTask:
    def __init__(self, executor: TaskExecutor):
        self.executor = executor

    async def execute(self, request: ApplyConfiguration, identity: str | None = None):
        configuration = request.configuration.model_dump(mode="json")
        canonical = json.dumps(configuration, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        path = self.executor.receipts.root / "configuration-inputs" / (digest + ".json")
        System(path.parent, settings=self.executor.settings).write(path.name, canonical)
        return self.executor.submit(
            Command(
                commandId=request.commandId,
                argv=[
                    sys.executable,
                    str(self.executor.settings.main_file),
                    "configure",
                    "--file",
                    str(path),
                    "--state-dir",
                    str(self.executor.receipts.root),
                ],
                timeoutSeconds=3600,
                maxOutputBytes=65536,
                serializationKey="host-configuration",
            )
        )
