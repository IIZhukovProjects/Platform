import json

from ..modules.applications import ApplicationManager
from ..modules.ingress import IngressManager
from .executor import Action, Command, TaskExecutor


class StopApplicationTask:
    def __init__(self, executor: TaskExecutor, applications: ApplicationManager):
        self.executor = executor
        self.applications = applications

    async def execute(self, request: Action, identity: str | None = None):
        command = Command(
            **self.applications.project_command(
                identity, ["down", "--remove-orphans"], request
            )
        )
        import sys

        script = "import json,subprocess,sys; args=json.loads(sys.argv[1]); project=args[3]; ids=subprocess.check_output(args[:-2]+['ps','--all','--quiet'],text=True).split(); records=json.loads(subprocess.check_output(['docker','inspect',*ids])) if ids else []; assert all(r.get('Config',{}).get('Labels',{}).get('platform.managed')=='true' and r.get('Config',{}).get('Labels',{}).get('com.docker.compose.project')==project for r in records),'Project contains unmanaged containers'; subprocess.run(args,check=True)"
        command.serializationKey = "platform-" + identity
        command.argv = [sys.executable, "-c", script, json.dumps(command.argv)]
        private_ip = self.executor.settings.private_ip
        if private_ip:
            self.executor.post_actions[request.commandId] = lambda: IngressManager(
                self.executor.receipts.root,
                private_ip,
                config_path=self.executor.settings.ingress_config,
            ).remove_project_routes(identity)
        return self.executor.submit(command)
