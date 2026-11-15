import asyncio
import hashlib
import hmac
import json
import re
import time
from pathlib import Path
from typing import Literal, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator

from opentelemetry.trace import SpanKind
from ..infrastructure.tracing import span
from ..infrastructure.errors import AgentError
from ..infrastructure.process import ProcessRunner, process_stamp
from ..infrastructure.storage import Receipts


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Command(Input):
    commandId: str = Field(pattern="^[a-zA-Z0-9_-]{1,100}$")
    argv: list[str] = Field(min_length=1, max_length=128)
    cwd: str | None = None
    serializationKey: str | None = Field(default=None, pattern="^[a-zA-Z0-9_-]{1,100}$")
    env: dict[str, str] = Field(default_factory=dict)
    timeoutSeconds: float = Field(default=60, gt=0, le=3600)
    maxOutputBytes: int = Field(default=65536, ge=1024, le=1048576)

    @field_validator("argv")
    @classmethod
    def argv_valid(cls, value):
        if any(("\x00" in part or len(part) > 32768 for part in value)) or not value[0]:
            raise ValueError("Invalid argv")
        return value

    @field_validator("env")
    @classmethod
    def env_valid(cls, value):
        if len(value) > 128 or any(
            (
                not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", k)
                or "\x00" in v
                or len(v) > 32768
                for k, v in value.items()
            )
        ):
            raise ValueError("Invalid environment")
        return value

    @field_validator("cwd")
    @classmethod
    def cwd_valid(cls, value):
        if value is not None and (
            not Path(value).is_absolute() or not Path(value).is_dir()
        ):
            raise ValueError("cwd must be an existing absolute directory")
        return value


class Action(Input):
    commandId: str = Field(pattern="^[a-zA-Z0-9_-]{1,100}$")
    timeoutSeconds: float = Field(default=120, gt=0, le=3600)


class ServiceAction(Action):
    action: Literal["start", "stop", "restart", "status"]


Request = TypeVar("Request", contravariant=True)


class TaskHandler(Protocol[Request]):
    async def execute(self, request: Request, identity: str | None = None) -> dict: ...


class TaskExecutor:
    def __init__(self, receipts: Receipts, runner: ProcessRunner, settings):
        self.settings = settings
        self.receipts = receipts
        self.runner = runner
        self.tasks = {}
        self.processes = {}
        self.project_locks = {}
        self.concurrency = asyncio.Semaphore(4)
        self.post_actions = {}

    async def run_inner(self, command: Command):
        identity = command.commandId
        async with self.concurrency:
            if self.receipts.get(identity)["cancel_requested"]:
                self.receipts.update(identity, status="cancelled", finished=time.time())
                return
            try:
                env = dict(self.settings.process_environment)
                env.update(command.env)
                process = await self.runner.spawn(
                    *command.argv,
                    cwd=command.cwd,
                    env=env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )
                self.processes[identity] = process
                stamp = process_stamp(process.pid)
                self.receipts.update(
                    identity,
                    status="running",
                    started=time.time(),
                    pid=process.pid,
                    process_stamp=stamp,
                )

                async def drain():
                    output = bytearray()
                    truncated = False
                    while block := (await process.stdout.read(8192)):
                        remaining = command.maxOutputBytes - len(output)
                        output.extend(block[: max(0, remaining)])
                        truncated = truncated or len(block) > remaining
                        self.receipts.update(
                            identity, output=bytes(output), truncated=int(truncated)
                        )
                    return await process.wait()

                try:
                    if self.receipts.get(identity)["cancel_requested"]:
                        self.runner.kill_group(process.pid)
                    code = await asyncio.wait_for(drain(), command.timeoutSeconds)
                    cancelled = bool(self.receipts.get(identity)["cancel_requested"])
                    if (
                        code == 0
                        and (not cancelled)
                        and (identity in self.post_actions)
                    ):
                        try:
                            await asyncio.to_thread(self.post_actions[identity])
                        except Exception:
                            self.receipts.update(
                                identity,
                                status="needs_attention",
                                finished=time.time(),
                                exit_code=code,
                                error="Command completed but follow-up action requires reconciliation",
                            )
                            return
                    self.receipts.update(
                        identity,
                        status="cancelled"
                        if cancelled
                        else "succeeded"
                        if code == 0
                        else "failed",
                        finished=time.time(),
                        exit_code=code,
                        error=None
                        if code == 0 or cancelled
                        else "Process exited unsuccessfully",
                    )
                except asyncio.TimeoutError:
                    self.runner.kill_group(process.pid)
                    await process.wait()
                    self.receipts.update(
                        identity,
                        status="failed",
                        finished=time.time(),
                        exit_code=process.returncode,
                        error="Command timed out",
                    )
                except asyncio.CancelledError:
                    self.runner.kill_group(process.pid)
                    await process.wait()
                    self.receipts.update(
                        identity,
                        status="needs_attention",
                        finished=time.time(),
                        error="Agent stopped during command; reconcile side effects",
                    )
                    raise
            except (OSError, ValueError):
                self.receipts.update(
                    identity,
                    status="failed",
                    finished=time.time(),
                    error="Unable to launch command",
                )
            finally:
                self.processes.pop(identity, None)
                self.post_actions.pop(identity, None)

    async def run(self, command: Command):
        with span("agent command", SpanKind.INTERNAL):
            await self._run(command)

    async def _run(self, command: Command):
        if command.serializationKey or "--project-name" in command.argv:
            key = (
                command.serializationKey
                or command.argv[command.argv.index("--project-name") + 1]
            )
            async with self.project_locks.setdefault(key, asyncio.Lock()):
                await self.run_inner(command)
        else:
            await self.run_inner(command)

    def submit(self, command: Command):
        payload = command.model_dump(mode="json")
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        with self.receipts.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT digest FROM commands WHERE id=?", (command.commandId,)
            ).fetchone()
            if old:
                if not hmac.compare_digest(old["digest"], digest):
                    raise AgentError(
                        409, "commandId already belongs to a different payload"
                    )
                return self.receipts.public(command.commandId)
            db.execute(
                "INSERT INTO commands(id,digest,status,created) VALUES(?,?,?,?)",
                (command.commandId, digest, "queued", time.time()),
            )
        task = asyncio.create_task(self.run(command))
        self.tasks[command.commandId] = task
        task.add_done_callback(lambda _: self.tasks.pop(command.commandId, None))
        return self.receipts.public(command.commandId)

    async def cancel_all(self):
        pending = list(self.tasks.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    async def logs(self, identity: str, cursor: int = 0, limit: int = 65536):
        row = self.receipts.get(identity)
        output = row["output"]
        if cursor > len(output):
            raise AgentError(422, "Cursor beyond output")
        data = output[cursor : cursor + limit]
        return {
            "commandId": identity,
            "data": data.decode("utf-8", "replace"),
            "cursor": cursor,
            "nextCursor": cursor + len(data),
            "hasMore": cursor + len(data) < len(output),
            "truncated": bool(row["truncated"]),
        }

    async def cancel(self, identity: str):
        row = self.receipts.get(identity)
        if row["status"] not in ("queued", "running"):
            raise AgentError(409, "Command is already terminal")
        self.receipts.update(identity, cancel_requested=1)
        if identity in self.processes:
            process = self.processes[identity]
            self.runner.kill_group(process.pid)
        return self.receipts.public(identity)
