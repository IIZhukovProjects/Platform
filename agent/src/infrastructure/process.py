import asyncio
import os
import signal
from typing import Protocol

import psutil


def process_stamp(pid: int) -> str | None:
    try:
        return str(psutil.Process(pid).create_time())
    except psutil.Error:
        return None


def stop_group(pid: int, stamp: str | None):
    if stamp and process_stamp(pid) == stamp:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


class ProcessRunner(Protocol):
    async def spawn(self, *argv, **kwargs) -> asyncio.subprocess.Process: ...
    def kill_group(self, pid: int) -> None: ...


class LocalProcessRunner:
    def __init__(self, settings):
        self.environment = settings.process_environment

    async def spawn(self, *argv, **kwargs):
        return await asyncio.create_subprocess_exec(*argv, **kwargs)

    def kill_group(self, pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


class PtySession:
    """Own the shell and its descriptors independently from the websocket transport."""

    def __init__(self, environment):
        self.environment = environment
        self.master = -1
        self.slave = -1
        self.process = None

    async def start(self):
        import pty

        self.master, self.slave = pty.openpty()
        self.process = None
        try:
            self.process = await asyncio.create_subprocess_exec(
                "/bin/sh",
                "-l",
                stdin=self.slave,
                stdout=self.slave,
                stderr=self.slave,
                start_new_session=True,
                env={
                    "PATH": self.environment["PATH"],
                    "TERM": "xterm-256color",
                    "HOME": self.environment["HOME"],
                },
            )
            os.close(self.slave)
            self.slave = -1
        except BaseException:
            self.close_descriptors()
            raise

    async def read(self):
        try:
            return await asyncio.to_thread(os.read, self.master, 4096)
        except OSError:
            return b""

    def write(self, value):
        os.write(self.master, value.encode())

    def resize(self, rows, columns):
        import fcntl
        import struct
        import termios

        fcntl.ioctl(
            self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0)
        )

    def close_descriptors(self):
        for name in ("master", "slave"):
            descriptor = getattr(self, name)
            if descriptor != -1:
                setattr(self, name, -1)
                os.close(descriptor)

    async def close(self):
        if self.process and self.process.returncode is None:
            stop_group(self.process.pid, process_stamp(self.process.pid))
            await self.process.wait()
        self.close_descriptors()
