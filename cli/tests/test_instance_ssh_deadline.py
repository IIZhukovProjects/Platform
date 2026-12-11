"""Real Paramiko request stalls over socketpair, without a listener or account."""

from contextlib import contextmanager
import os
import socket
import threading
import time
from types import SimpleNamespace

import paramiko
import pytest

from platform_cli.client import ClientError
from platform_cli.instance_ssh import Remote


@contextmanager
def peer(tmp_path, stall):
    release, entered, renamed = threading.Event(), threading.Event(), threading.Event()
    operations = []

    def wait(stage):
        if stall == stage:
            entered.set()
            release.wait(5)

    class Auth(paramiko.ServerInterface):
        def check_auth_password(self, username, password):
            return paramiko.AUTH_SUCCESSFUL

        def check_channel_request(self, kind, chanid):
            wait('channel')
            return paramiko.OPEN_SUCCEEDED

        def check_channel_exec_request(self, channel, command):
            wait('exec')
            if stall in ('channel', 'exec', 'stdin'):
                return True

            def output():
                try:
                    # Let Paramiko send the exec ACK before an immediate EOF.
                    time.sleep(0.01)
                    if stall == 'continuous-output':
                        entered.set()
                        while not release.wait(0.01):
                            channel.sendall(b'progress\n')
                    else:
                        channel.sendall(b'complete')
                        channel.send_exit_status(0)
                        channel.close()
                except (OSError, EOFError, paramiko.SSHException):
                    pass
            threading.Thread(target=output, daemon=True).start()
            return True

        def check_channel_subsystem_request(self, channel, name):
            wait('subsystem')
            return super().check_channel_subsystem_request(channel, name)

    class Handle(paramiko.SFTPHandle):
        def chattr(self, attr):
            os.fchmod(self.writefile.fileno(), attr.st_mode)
            return paramiko.SFTP_OK

        def write(self, offset, data):
            wait('write')
            return super().write(offset, data)

        def read(self, offset, length):
            wait('read')
            return super().read(offset, length)

        def close(self):
            wait('close')
            return super().close()

    class Files(paramiko.SFTPServerInterface):
        def open(self, path, flags, attr):
            target = tmp_path / path.lstrip('/')
            fd = os.open(target, flags, 0o600)
            handle = Handle(flags)
            if flags & os.O_WRONLY:
                handle.writefile = os.fdopen(fd, 'wb', buffering=0)
            else:
                handle.readfile = os.fdopen(fd, 'rb', buffering=0)
            return handle

        def posix_rename(self, before, after):
            wait('rename')
            os.replace(tmp_path / before.lstrip('/'), tmp_path / after.lstrip('/'))
            operations.append('rename')
            renamed.set()
            return paramiko.SFTP_OK

        def remove(self, path):
            operations.append('remove')
            (tmp_path / path.lstrip('/')).unlink()
            return paramiko.SFTP_OK

    class Subsystem(paramiko.SFTPServer):
        def start_subsystem(self, name, transport, channel):
            wait('negotiation')
            return super().start_subsystem(name, transport, channel)

    one, two = socket.socketpair()
    server, client = paramiko.Transport(one), paramiko.Transport(two)
    key = paramiko.RSAKey.generate(2048)
    server.add_server_key(key)
    server.set_subsystem_handler('sftp', Subsystem, Files)
    thread = threading.Thread(target=lambda: server.start_server(server=Auth()), daemon=True)
    thread.start()
    try:
        client.connect(hostkey=key, username='local-qa', password='local-qa')
        remote = Remote(SimpleNamespace(get_transport=lambda: client,
            open_sftp=client.open_sftp_client, close=client.close), 'local-qa')
        yield SimpleNamespace(remote=remote, client=client, entered=entered,
            release=release, renamed=renamed, operations=operations)
    finally:
        release.set()
        client.close()
        server.close()
        one.close()
        two.close()
        thread.join(timeout=1)


@pytest.mark.parametrize('stall', ['channel', 'exec', 'stdin', 'continuous-output'])
def test_command_deadline_covers_setup_input_and_continuous_output(tmp_path, stall):
    with peer(tmp_path, stall) as qa:
        started = time.monotonic()
        with pytest.raises(ClientError, match='timed out; remote outcome is unknown'):
            qa.remote.command('qa-only', timeout=0.2,
                stdin=b'q' * (4 * 1024**2) if stall == 'stdin' else None)
        assert time.monotonic() - started < 1.5
        assert not qa.client.is_active()
        started = time.monotonic()
        with pytest.raises(ClientError, match='connection expired'):
            qa.remote.command('must-not-retry')
        assert time.monotonic() - started < 0.1


@pytest.mark.parametrize('stall', ['channel', 'subsystem', 'negotiation', 'write', 'close', 'rename'])
def test_sftp_upload_deadline_includes_setup_close_and_rename(tmp_path, stall):
    with peer(tmp_path, stall) as qa:
        started = time.monotonic()
        with pytest.raises(ClientError, match='timed out; remote outcome is unknown'):
            qa.remote.put(b'local-qa-private-content', '/final', timeout=0.2)
        assert qa.entered.is_set()
        assert time.monotonic() - started < 1.5
        assert not qa.client.is_active()
        assert 'remove' not in qa.operations  # No unbounded remote cleanup after expiry.
        assert not (tmp_path / 'final').exists()
        if stall == 'rename':
            # SSH disconnect cannot cancel an already accepted remote operation.
            qa.release.set()
            assert qa.renamed.wait(1)
            assert (tmp_path / 'final').read_bytes() == b'local-qa-private-content'
            assert (tmp_path / 'final').stat().st_mode & 0o777 == 0o600


def test_sftp_read_deadline_closes_transport(tmp_path):
    (tmp_path / 'source').write_bytes(b'local-qa')
    with peer(tmp_path, 'read') as qa:
        started = time.monotonic()
        with pytest.raises(ClientError, match='remote outcome is unknown'):
            qa.remote.read('/source', timeout=0.2)
        assert qa.entered.is_set()
        assert time.monotonic() - started < 1.5
        assert not qa.client.is_active()


def test_success_cancels_deadline_and_connection_remains_reusable(tmp_path):
    with peer(tmp_path, None) as qa:
        assert qa.remote.command('qa-only', timeout=0.3) == 'complete'
        time.sleep(0.35)
        assert qa.client.is_active()
        assert qa.remote.command('qa-only', timeout=0.3) == 'complete'


@pytest.mark.parametrize('timeout', [0, -1, float('inf'), float('nan')])
def test_invalid_timeout_never_contacts_client(timeout):
    remote = Remote(SimpleNamespace(), 'local-qa')
    with pytest.raises(ClientError, match='finite positive'):
        remote.command('qa-only', timeout=timeout)


@pytest.mark.parametrize('completion', [0.9, 1.1])
def test_completion_is_decided_once_and_any_expiry_retires_client(monkeypatch, completion):
    from platform_cli import instance_ssh
    clocks = iter([0.0, completion, 1.1])
    monkeypatch.setattr(instance_ssh.time, 'monotonic', lambda: next(clocks))
    closed = threading.Event()
    timers = []

    class Timer:
        def __init__(self, timeout, callback):
            self.cancelled = False
            timers.append(self)
        def start(self): pass  # Simulate the watchdog thread not being scheduled.
        def cancel(self): self.cancelled = True

    monkeypatch.setattr(instance_ssh.threading, 'Timer', Timer)
    remote = Remote(SimpleNamespace(close=closed.set), 'local-qa')
    if completion < 1:
        with remote._deadline(1, 'Local QA'):
            pass
        assert not remote._expired.is_set() and not closed.is_set()
    else:
        with pytest.raises(ClientError, match='remote outcome is unknown'):
            with remote._deadline(1, 'Local QA'):
                pass
        assert remote._expired.is_set() and closed.wait(1)
        with pytest.raises(ClientError, match='connection expired'):
            remote.command('must-not-retry')
    assert timers[0].cancelled


@pytest.mark.parametrize('setup', ['command', 'sftp', 'exec-ack'])
@pytest.mark.parametrize('watchdog_fired', [False, True])
def test_late_setup_never_admits_exec_sftp_body_or_stdin(monkeypatch, setup, watchdog_fired):
    from platform_cli import instance_ssh
    now, timers, effects = [0.0], [], []
    closed = threading.Event()
    monkeypatch.setattr(instance_ssh.time, 'monotonic', lambda: now[0])

    class Timer:
        def __init__(self, timeout, callback):
            self.callback = callback
            timers.append(self)
        def start(self): pass
        def cancel(self): pass

    def late():
        now[0] = 2.0
        if watchdog_fired:
            timers[0].callback()

    class Channel:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def settimeout(self, value): pass
        def set_combine_stderr(self, value): pass
        def exec_command(self, command):
            effects.append('exec')
            if setup == 'exec-ack': late()
        def sendall(self, value): effects.append('stdin')
        def shutdown_write(self): effects.append('eof')

    def open_session(**kwargs):
        if setup != 'exec-ack': late()
        return Channel()

    monkeypatch.setattr(instance_ssh.threading, 'Timer', Timer)
    client = SimpleNamespace(close=closed.set,
        get_transport=lambda: SimpleNamespace(open_session=open_session),
        open_sftp=lambda: open_session())
    remote = Remote(client, 'local-qa')
    with pytest.raises(ClientError, match='remote outcome is unknown'):
        if setup == 'sftp':
            with remote.sftp(timeout=1):
                effects.append('body')
        else:
            remote.command('must-not-run-late', timeout=1, stdin=b'local-qa')
    assert effects == (['exec'] if setup == 'exec-ack' else [])
    assert remote._expired.is_set() and closed.wait(1)
