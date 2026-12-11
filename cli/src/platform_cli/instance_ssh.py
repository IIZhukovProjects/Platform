"""SSH transport for cluster installation, with verification before authentication."""

import base64
import hashlib
import select
import shlex
import socketserver
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import paramiko

from .client import ClientError


def fingerprint(key):
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def open_host(host, password=None, *, bastion=None, expected=None, confirm=None,
              identity_file=None, port=22, username="root"):
    client = paramiko.SSHClient()
    known_hosts = Path.home() / ".ssh/known_hosts"
    if not expected and known_hosts.is_file():
        client.load_host_keys(str(known_hosts))

    class Verify(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, client, hostname, key):
            actual = fingerprint(key)
            if expected:
                if actual != expected:
                    raise ClientError(f"SSH host key changed for {hostname}")
            elif confirm is None or not confirm(hostname, actual):
                raise ClientError(f"SSH host key unconfirmed for {hostname}")

    client.set_missing_host_key_policy(Verify())
    via = (
        bastion.get_transport().open_channel(
            "direct-tcpip", (host, port), ("127.0.0.1", 0), timeout=15
        )
        if bastion
        else None
    )
    try:
        client.connect(
            host,
            port=port,
            username=username,
            password=password,
            pkey=paramiko.PKey.from_path(Path(identity_file).expanduser()) if identity_file else None,
            timeout=15,
            banner_timeout=15,
            auth_timeout=15,
            look_for_keys=False,
            allow_agent=False,
            sock=via,
        )
        transport = client.get_transport()
        transport.set_keepalive(15)
        return Remote(client, fingerprint(transport.get_remote_server_key()))
    except (OSError, paramiko.SSHException, ClientError):
        client.close()
        if via:
            via.close()
        raise


class Remote:
    def __init__(self, client, key):
        self.client, self.key = client, key

    def command(self, *argv, stdin=None, timeout=1800):
        script = shlex.join(argv)
        with self.client.get_transport().open_session(timeout=20) as channel:
            channel.set_combine_stderr(False)
            channel.exec_command(script)
            if stdin is not None:
                channel.sendall(stdin)
            channel.shutdown_write()
            output = bytearray()
            deadline = time.monotonic() + timeout
            while True:
                if channel.recv_ready():
                    output.extend(channel.recv(65536))
                if channel.recv_stderr_ready():
                    channel.recv_stderr(65536)
                if channel.exit_status_ready() and not (
                    channel.recv_ready() or channel.recv_stderr_ready()
                ):
                    break
                if time.monotonic() >= deadline:
                    raise ClientError("Remote command timed out: " + " ".join(argv[:2]))
                select.select([channel], [], [], 0.5)
            if channel.recv_exit_status():
                raise ClientError("Remote command failed: " + " ".join(argv[:2]))
        return output.decode()

    def put(self, source, destination, mode=0o600):
        with self.client.open_sftp() as sftp:
            temporary = destination + ".upload"
            created = False
            try:
                with sftp.open(temporary, "xw") as target:
                    created = True
                    target.chmod(mode)
                    if isinstance(source, Path):
                        with source.open("rb") as local:
                            for block in iter(lambda: local.read(1024 * 1024), b""):
                                if len(block) > 32768:
                                    # Public Paramiko API: at most 31 queued
                                    # prefix writes, then the normal final write
                                    # drains every ACK/error before another 1MiB.
                                    target.set_pipelined(True)
                                    target.write(block[:-32768])
                                    target.set_pipelined(False)
                                    target.write(block[-32768:])
                                else:
                                    target.write(block)
                    else:
                        target.write(source)
                sftp.posix_rename(temporary, destination)
            except BaseException:
                if created:
                    try:
                        sftp.remove(temporary)
                    except OSError:
                        pass
                raise

    def read(self, path):
        with self.client.open_sftp() as sftp, sftp.open(path, "rb") as stream:
            return stream.read()

    @contextmanager
    def forward(self, address, port):
        transport = self.client.get_transport()

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                channel = None
                try:
                    channel = transport.open_channel(
                        "direct-tcpip", (address, port), self.client_address, timeout=10
                    )
                    while True:
                        ready, _, _ = select.select([self.request, channel], [], [], 30)
                        for source in ready:
                            block = source.recv(65536)
                            if not block:
                                return
                            (
                                channel if source is self.request else self.request
                            ).sendall(block)
                except (OSError, EOFError, paramiko.SSHException):
                    pass
                finally:
                    if channel is not None:
                        channel.close()

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True

        with Server(("127.0.0.1", 0), Handler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                yield server.server_address[1]
            finally:
                server.shutdown()
