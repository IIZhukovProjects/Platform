"""SSH host-key pinning, authentication, commands and SFTP transport."""

import base64
import hashlib
import io
import os
from pathlib import Path
import shlex
import socket
import paramiko
from .execution import checkpoint
from agent.src.infrastructure.tracing import span, trace_call


class SSHError(RuntimeError):
    pass


@trace_call("ssh connect")
def connect_ssh(host, state_dir):
    checkpoint()
    if host.get("host_key_confirmation_required") and not host.get(
        "expected_fingerprint"
    ):
        raise SSHError("Confirm SSH host key after connection change")
    known = Path(state_dir) / "known_hosts"
    known.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    client = paramiko.SSHClient()
    # An explicit pin must be checked before credentials are sent, even if the local
    # cache was changed by another replica or an interrupted host-key confirmation.
    if known.exists() and not host.get("expected_fingerprint"):
        client.load_host_keys(str(known))

    class PinPolicy(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, cli, hostname, key):
            fingerprint = "SHA256:" + base64.b64encode(
                hashlib.sha256(key.asbytes()).digest()
            ).decode().rstrip("=")
            expected = host.get("expected_fingerprint")
            if expected and expected != fingerprint:
                raise SSHError("SSH fingerprint mismatch")
            cli.get_host_keys().add(hostname, key.get_name(), key)

    client.set_missing_host_key_policy(PinPolicy())
    args = dict(
        hostname=host["ssh_host"],
        port=int(host.get("ssh_port", 22)),
        username=host.get("ssh_user", "root"),
        timeout=20,
        banner_timeout=20,
        auth_timeout=20,
        allow_agent=False,
        look_for_keys=False,
    )
    if host.get("private_key"):
        args["pkey"] = parse_private_key(host["private_key"])
    elif host.get("password"):
        args["password"] = host["password"]
    else:
        raise SSHError("SSH credential required")
    try:
        with span("authenticate", attributes={"server.address": args["hostname"], "server.port": args["port"]}):
            client.connect(**args)
    except Exception:
        client.close()
        raise
    client._platform_root = args["username"] == "root"
    key = client.get_transport().get_remote_server_key()
    fingerprint = "SHA256:" + base64.b64encode(
        hashlib.sha256(key.asbytes()).digest()
    ).decode().rstrip("=")
    if host.get("expected_fingerprint") and fingerprint != host["expected_fingerprint"]:
        client.close()
        raise SSHError("SSH fingerprint mismatch")
    try:
        checkpoint()
        client.save_host_keys(str(known))
        os.chmod(known, 0o600)
    except Exception:
        client.close()
        raise
    return client, fingerprint


def parse_private_key(value):
    for cls in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
        try:
            return cls.from_private_key(io.StringIO(value))
        except (paramiko.SSHException, ValueError):
            pass
    raise SSHError("Unsupported SSH private key")


@trace_call("ssh exec")
def run_ssh(client, command, sudo=True):
    checkpoint()
    # Never include credentials in command text or returned diagnostics.
    command = "set -eu; " + command
    if sudo and not getattr(client, "_platform_root", False):
        command = "sudo -n sh -c " + shlex.quote(command)
    _, stdout, stderr = client.exec_command(command, timeout=600)
    output = stdout.read().decode()
    stderr.read()
    status = stdout.channel.recv_exit_status()
    if status:
        raise SSHError(
            f"Remote bootstrap step failed (exit {status}); inspect VPS journal"
        )
    checkpoint()
    return output


@trace_call("sftp upload")
def upload_file(client, destination, value, mode=0o600):
    """Write into an existing private SFTP directory; executes no remote command."""
    checkpoint()
    sftp = client.open_sftp()
    try:
        with sftp.file(destination, "wb") as stream:
            sftp.chmod(destination, mode)
            stream.write(value.encode() if isinstance(value, str) else value)
    finally:
        sftp.close()


@trace_call("ssh host key")
def inspect_host_key(host, port):
    connection = socket.create_connection((host, port), timeout=10)
    transport = paramiko.Transport(connection)
    try:
        transport.start_client(timeout=10)
        key = transport.get_remote_server_key()
        return {
            "fingerprint": "SHA256:"
            + base64.b64encode(hashlib.sha256(key.asbytes()).digest())
            .decode()
            .rstrip("="),
            "type": key.get_name(),
            "data": key.get_base64(),
        }
    finally:
        transport.close()
        connection.close()


def trust_host_key(state_dir, challenge, current):
    import fcntl
    import tempfile

    with open(state_dir / "known_hosts.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        known = paramiko.HostKeys()
        path = state_dir / "known_hosts"
        if path.exists():
            known.load(str(path))
        key = paramiko.PKey.from_type_string(
            current["type"], base64.b64decode(current["data"])
        )
        hostname = (
            challenge["host"]
            if challenge["port"] == 22
            else "[" + challenge["host"] + "]:" + str(challenge["port"])
        )
        known.add(hostname, current["type"], key)
        fd, tmp = tempfile.mkstemp(dir=state_dir)
        os.close(fd)
        try:
            known.save(tmp)
            os.chmod(tmp, 384)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
