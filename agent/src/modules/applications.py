import asyncio
import json
import re
import time
from types import SimpleNamespace

from ..infrastructure.errors import AgentError


class ApplicationManager:
    def __init__(self, receipts, runner):
        self.receipts = receipts
        self.runner = runner

    def project_path(self, identity):
        if not re.fullmatch("[a-zA-Z0-9_-]{1,64}", identity):
            raise AgentError(422, "Invalid project ID")
        path = self.receipts.root / "projects" / identity
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        return path

    def project_command(self, identity, action, request):
        self.project_path(identity)
        with self.receipts.connect() as db:
            row = db.execute(
                "SELECT * FROM projects WHERE id=?", (identity,)
            ).fetchone()
        if row is None:
            raise AgentError(404, "No owned project manifest")
        return dict(
            commandId=request.commandId,
            argv=[
                "docker",
                "compose",
                "--project-name",
                "platform-" + identity,
                "--file",
                row["manifest"],
                *action,
            ],
            timeoutSeconds=request.timeoutSeconds,
        )

    async def read_project(self, identity: str):
        command = self.project_command(
            identity,
            ["ps", "--all", "--format", "json"],
            SimpleNamespace(commandId="read-status", timeoutSeconds=120),
        )
        process = None
        try:
            process = await self.runner.spawn(
                *command["argv"],
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
                env={"PATH": self.runner.environment["PATH"]},
            )
            output = await asyncio.wait_for(process.stdout.read(1048577), 20)
            if len(output) > 1048576:
                self.runner.kill_group(process.pid)
                raise AgentError(502, "Project status output exceeds limit")
            await asyncio.wait_for(process.wait(), 20)
            if process.returncode != 0:
                raise AgentError(502, "Docker project status failed")
            text = output.decode("utf-8", "replace").strip()
            try:
                containers = (
                    json.loads(text)
                    if text.startswith("[")
                    else [json.loads(line) for line in text.splitlines() if line]
                )
            except ValueError:
                raise AgentError(502, "Invalid Docker status output")
            return {
                "projectId": identity,
                "observedAt": time.time(),
                "containers": containers,
            }
        except (OSError, asyncio.TimeoutError):
            raise AgentError(502, "Docker project status unavailable")
        finally:
            if process and process.returncode is None:
                self.runner.kill_group(process.pid)
                await process.wait()

    async def list_projects(self):
        with self.receipts.connect() as db:
            rows = db.execute(
                "SELECT id,digest FROM projects ORDER BY id LIMIT 101"
            ).fetchall()
        if len(rows) > 100:
            raise AgentError(422, "Project inventory exceeds safe planning limit")
        result = []
        for row in rows:
            state = await self.read_project(row["id"])
            result.append(
                {
                    "projectId": row["id"],
                    "digest": row["digest"],
                    "containers": state["containers"],
                }
            )
        return {"projects": result, "observedAt": time.time()}
