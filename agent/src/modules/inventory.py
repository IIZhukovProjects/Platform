import asyncio
import json
import platform
import re
import shutil
import time

import psutil


class Inventory:
    def __init__(self, receipts, identity, runner, configurator):
        self.configurator = configurator
        self.receipts = receipts
        self.identity = identity
        self.runner = runner

    async def docker_inventory(self):
        if shutil.which("docker") is None:
            return {
                "cliAvailable": False,
                "availability": "unavailable",
                "containers": [],
                "runningCount": None,
            }
        process = None
        try:
            process = await self.runner.spawn(
                "docker",
                "ps",
                "--all",
                "--no-trunc",
                "--format",
                "json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
                env={"PATH": self.runner.environment["PATH"]},
            )
            output = await asyncio.wait_for(process.stdout.read(1048577), 5)
            if len(output) > 1048576:
                raise ValueError("Inventory exceeds size limit")
            await asyncio.wait_for(process.wait(), 5)
            if process.returncode != 0:
                raise ValueError("Docker daemon unavailable")
            rows = [json.loads(line) for line in output.decode().splitlines() if line]
            if len(rows) > 100:
                raise ValueError("Inventory exceeds object limit")
            containers = [
                {
                    k: row.get(k)
                    for k in (
                        "ID",
                        "Names",
                        "Image",
                        "State",
                        "Status",
                        "Ports",
                        "Labels",
                    )
                }
                for row in rows
            ]
            return {
                "cliAvailable": True,
                "availability": "available",
                "containers": containers,
                "runningCount": sum((row.get("State") == "running" for row in rows)),
            }
        except (OSError, ValueError, asyncio.TimeoutError):
            return {
                "cliAvailable": True,
                "availability": "unavailable",
                "containers": [],
                "runningCount": None,
            }
        finally:
            if process and process.returncode is None:
                self.runner.kill_group(process.pid)
                await process.wait()

    async def runtime_version(self, argv):
        if shutil.which("docker") is None:
            return None
        process = None
        try:
            process = await self.runner.spawn(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
                env={"PATH": self.runner.environment["PATH"]},
            )
            output = await asyncio.wait_for(process.stdout.read(129), 3)
            await asyncio.wait_for(process.wait(), 3)
            value = output.decode("utf-8", "replace").strip()
            if (
                process.returncode == 0
                and len(output) <= 128
                and re.fullmatch(
                    "v?\\d+\\.\\d+\\.\\d+(?:[-+._~][a-zA-Z0-9._~+-]+)?", value
                )
            ):
                return value
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            if process and process.returncode is None:
                self.runner.kill_group(process.pid)
                await process.wait()
        return None

    async def system(self):
        memory = psutil.virtual_memory()
        disk = psutil.disk_usage("/")
        try:
            booted_at = psutil.boot_time()
        except (OSError, psutil.Error):
            booted_at = None
        try:
            release = platform.freedesktop_os_release()
            distribution = {
                "id": release.get("ID"),
                "name": release.get("NAME"),
                "versionId": release.get("VERSION_ID"),
            }
        except OSError:
            distribution = None
        docker_version, compose_version = await asyncio.gather(
            self.runtime_version(
                ["docker", "version", "--format", "{{.Server.Version}}"]
            ),
            self.runtime_version(["docker", "compose", "version", "--short"]),
        )
        return {
            "agent": self.identity.public(),
            "configuration": self.configurator.status(),
            "distribution": distribution,
            "runtime": {
                "dockerVersion": docker_version,
                "composeVersion": compose_version,
            },
            "observedAt": time.time(),
            "hostname": platform.node(),
            "os": platform.system(),
            "osVersion": platform.release(),
            "architecture": platform.machine(),
            "cpu": {
                "cores": psutil.cpu_count(),
                "usageRatio": psutil.cpu_percent() / 100,
            },
            "memory": {
                "totalBytes": memory.total,
                "usedBytes": memory.used,
                "availableBytes": memory.available,
            },
            "disk": {
                "path": "/",
                "totalBytes": disk.total,
                "usedBytes": disk.used,
                "freeBytes": disk.free,
            },
            "bootedAt": booted_at,
            "docker": await self.docker_inventory(),
        }
