"""SSH transport for cluster installation, with verification before authentication."""

import base64
import hashlib
import math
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
        self._expired = threading.Event()

    @contextmanager
    def _deadline(self, timeout, operation):
        """Bound setup and cleanup too: Paramiko request ACKs ignore settimeout.

        Expiry closes this owned SSH client, including its channels/tunnels.
        Closing SSH is not proof that a remote command stopped or did not run.
        """
        if not math.isfinite(timeout) or timeout <= 0:
            raise ClientError("Expected a finite positive SSH operation timeout")
        if self._expired.is_set():
            raise ClientError("SSH connection expired; inspect the saved rollout receipt before reconnecting")
        deadline = time.monotonic() + timeout
        expired = threading.Event()
        lock = threading.Lock()
        finished = False

        def expire():
            nonlocal finished
            with lock:
                if finished:
                    return
                expired.set()
                self._expired.set()
            close_client()

        def close_client():
            try:
                self.client.close()
            except Exception:
                pass

        timer = threading.Timer(timeout, expire)
        timer.daemon = True
        timer.start()
        try:
            yield deadline
        except BaseException:
            if expired.is_set() or time.monotonic() >= deadline:
                raise ClientError(operation + " timed out; remote outcome is unknown; inspect the saved rollout receipt before retrying") from None
            raise
        finally:
            with lock:
                overdue = expired.is_set() or time.monotonic() >= deadline
                close_needed = overdue and not expired.is_set()
                if overdue:
                    expired.set()
                    self._expired.set()
                finished = True
            timer.cancel()
            if close_needed:
                # The caller can reach the deadline before the timer thread
                # is scheduled. Retire the client immediately, without making
                # that caller wait for SSH cleanup itself.
                threading.Thread(target=close_client, daemon=True).start()
        # Completion/expiry was decided once under the lock above. A later
        # clock read could turn an already completed operation into a timeout
        # after its watchdog had been cancelled, without retiring the client.
        if expired.is_set():
            raise ClientError(operation + " timed out; remote outcome is unknown; inspect the saved rollout receipt before retrying")

    @contextmanager
    def sftp(self, *, timeout=1800):
        # Start the watchdog before open_sftp: channel/subsystem/version ACKs
        # can all block before an SFTPClient is available to set a timeout on.
        with self._deadline(timeout, "Remote SFTP operation") as deadline:
            with self.client.open_sftp() as sftp:
                self._check_deadline(deadline)
                yield sftp

    def _check_deadline(self, deadline):
        # A setup call can return after expiry while the watchdog is delayed.
        # Never admit a new remote action just because that call returned.
        if self._expired.is_set() or time.monotonic() >= deadline:
            raise ClientError("SSH operation timed out; remote outcome is unknown; inspect the saved rollout receipt before retrying")

    def command(self, *argv, stdin=None, timeout=1800):
        script = shlex.join(argv)
        with self._deadline(timeout, "Remote command " + " ".join(argv[:2])) as deadline, self.client.get_transport().open_session(timeout=min(20, timeout)) as channel:
            self._check_deadline(deadline)
            channel.settimeout(max(0.001, deadline - time.monotonic()))
            channel.set_combine_stderr(False)
            channel.exec_command(script)
            self._check_deadline(deadline)
            if stdin is not None:
                channel.sendall(stdin)
                self._check_deadline(deadline)
            channel.shutdown_write()
            output = bytearray()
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
                    raise ClientError("Remote command deadline exceeded")
                select.select([channel], [], [], 0.5)
            if channel.recv_exit_status():
                raise ClientError("Remote command failed: " + " ".join(argv[:2]))
        return output.decode()

    def put(self, source, destination, mode=0o600, *, timeout=1800, progress=None):
        with self.sftp(timeout=timeout) as sftp:
            temporary = destination + ".upload"
            created = False
            try:
                with sftp.open(temporary, "xw") as target:
                    created = True
                    target.chmod(mode)
                    if isinstance(source, Path):
                        with source.open("rb") as local:
                            transferred = 0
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
                                transferred += len(block)
                                if progress:
                                    progress(transferred)
                    else:
                        target.write(source)
                sftp.posix_rename(temporary, destination)
            except BaseException:
                if created and not self._expired.is_set():
                    try:
                        sftp.remove(temporary)
                    except OSError:
                        pass
                raise

    def read(self, path, *, timeout=1800):
        with self.sftp(timeout=timeout) as sftp, sftp.open(path, "rb") as stream:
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
