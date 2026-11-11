"""Native pg_dump/pg_restore streaming for external PostgreSQL without host access."""

import json
import os
import shutil
import struct
import subprocess
import threading
import time
from platform_backend.common.errors import DomainError
from .network import NetworkPolicy


class LogicalPostgreSQL:
    def __init__(self, networks, dump="pg_dump", restore="pg_restore"):
        self.policy = NetworkPolicy(networks)
        self.dump = dump
        self.restore = restore

    def environment(self, connection, credential, database):
        credentials = json.loads(credential)
        hosts = [connection.host, *connection.fallbackHosts]
        addresses = [self.policy.address(h, connection.port) for h in hosts]
        return {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "PGHOST": ",".join(hosts),
            "PGHOSTADDR": ",".join(addresses),
            "PGPORT": str(connection.port),
            "PGDATABASE": database,
            "PGUSER": credentials["user"],
            "PGPASSWORD": credentials["password"],
            "PGSSLMODE": connection.tlsMode,
            "PGCONNECT_TIMEOUT": "5",
            "PGAPPNAME": "platform-backup",
        }

    def executable(self, binary):
        path = shutil.which(binary)
        if not path:
            raise DomainError(
                "unavailable",
                "PostgreSQL dump/restore tools are not installed in data-infra-worker",
            )
        return path

    def guard(self, process, ctx, done):
        end = time.monotonic() + 7200
        while not done.wait(0.2):
            try:
                ctx.check()
            except Exception:
                process.kill()
                return
            if time.monotonic() > end:
                process.kill()
                return

    def dump_resource(self, connection, credential, database, writer, ctx):
        process = subprocess.Popen(
            [self.executable(self.dump), "--format=custom", "--no-owner", "--no-acl"],
            env=self.environment(connection, credential, database),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        done = threading.Event()
        watcher = threading.Thread(
            target=self.guard, args=(process, ctx, done), daemon=True
        )
        watcher.start()
        try:
            while True:
                chunk = process.stdout.read(1048576)
                if not chunk:
                    break
                ctx.check()
                writer.write(struct.pack("!I", len(chunk)))
                writer.write(chunk)
            if process.wait() != 0:
                raise DomainError(
                    "unavailable",
                    "pg_dump failed; check database grants and client/server version compatibility",
                )
            writer.write(struct.pack("!I", 0))
        finally:
            done.set()
            watcher.join(timeout=1)
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()

    def archive(self, resources, get_connection, writer, ctx):
        for resource in resources:
            header = json.dumps({"name": resource.name}).encode()
            writer.write(struct.pack("!Q", len(header)))
            writer.write(header)
            connection, credential = get_connection(resource)
            self.dump_resource(connection, credential, resource.name, writer, ctx)
        writer.write(struct.pack("!Q", 0))

    def read_exact(self, reader, size):
        data = bytearray()
        while len(data) < size:
            chunk = reader.read(size - len(data))
            if not chunk:
                raise DomainError("unavailable", "Truncated logical backup stream")
            data.extend(chunk)
        return bytes(data)

    def restore_archive(self, reader, get_destination, ctx):
        while True:
            size = struct.unpack("!Q", self.read_exact(reader, 8))[0]
            if not size:
                return
            if size > 4096:
                raise DomainError("unavailable", "Invalid logical backup header")
            header = json.loads(self.read_exact(reader, size))
            resource, connection, credential = get_destination(header["name"])
            process = subprocess.Popen(
                [
                    self.executable(self.restore),
                    "--no-owner",
                    "--no-acl",
                    "--clean",
                    "--if-exists",
                    "--single-transaction",
                    "--exit-on-error",
                    "--role",
                    "o_" + resource.id,
                ],
                env=self.environment(connection, credential, resource.name),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            done = threading.Event()
            watcher = threading.Thread(
                target=self.guard, args=(process, ctx, done), daemon=True
            )
            watcher.start()
            try:
                while True:
                    size = struct.unpack("!I", self.read_exact(reader, 4))[0]
                    if not size:
                        break
                    if size > 1048576:
                        raise DomainError("unavailable", "Invalid logical backup frame")
                    ctx.check()
                    process.stdin.write(self.read_exact(reader, size))
                process.stdin.close()
                if process.wait() != 0:
                    raise DomainError(
                        "unavailable",
                        "pg_restore failed; new database transaction was rolled back",
                    )
            finally:
                done.set()
                watcher.join(timeout=1)
                if process.poll() is None:
                    process.kill()
                process.wait()
