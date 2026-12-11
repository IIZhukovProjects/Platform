from types import SimpleNamespace

import pytest

from platform_cli.instance_ssh import Remote


class Destination:
    def __init__(self, fail=None):
        self.events = []; self.content = bytearray(); self.pipelined = False
        self.pending = 0; self.max_pending = 0; self.fail = fail
    def __enter__(self): return self
    def __exit__(self, *args):
        self.events.append(("close",))
        if self.fail == "close": raise OSError("synthetic close error")
    def chmod(self, mode): self.events.append(("chmod", mode))
    def set_pipelined(self, value):
        self.pipelined = value; self.events.append(("pipeline", value))
    def write(self, data):
        self.events.append(("write", len(data), self.pipelined))
        if self.fail == "prefix" and self.pipelined: raise OSError("synthetic prefix error")
        self.pending += (len(data)+32767)//32768
        self.max_pending = max(self.max_pending, self.pending)
        self.content.extend(data)
        if not self.pipelined:
            if self.fail == "ack": raise OSError("synthetic queued ACK error")
            self.pending = 0


class Sftp:
    def __init__(self, target): self.target = target; self.events = target.events
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def open(self, path, mode):
        self.events.append(("open", path, mode))
        if self.target.fail == "exclusive": raise FileExistsError("unowned pre-existing upload")
        return self.target
    def posix_rename(self, before, after):
        assert self.events[-1] == ("close",)
        self.events.append(("rename", before, after))
    def remove(self, path): self.events.append(("remove", path))


def remote(target):
    return Remote(SimpleNamespace(open_sftp=lambda: Sftp(target)), "qa-key")


@pytest.mark.parametrize("size", [0, 1, 32768, 32769, 1048576, 2*1048576+12345])
def test_upload_windows_are_bounded_and_acknowledged_before_next_window(tmp_path, size):
    source = tmp_path/"image.tar"; payload = bytes(range(251))*(size//251)+bytes(range(size%251))
    source.write_bytes(payload)
    target = Destination()
    remote(target).put(source, "/private/image.tar")
    assert target.content == payload
    assert target.max_pending <= 32 and target.pending == 0
    assert target.events[:2] == [("open", "/private/image.tar.upload", "xw"), ("chmod", 0o600)]
    assert target.events[-2:] == [("close",), ("rename", "/private/image.tar.upload", "/private/image.tar")]
    transfers = target.events[2:-2]
    for offset in range(0, size, 1048576):
        length = min(size-offset, 1048576)
        expected = ([("pipeline", True), ("write", length-32768, True),
                     ("pipeline", False), ("write", 32768, False)] if length>32768
                    else [("write", length, False)])
        assert transfers[:len(expected)] == expected
        transfers = transfers[len(expected):]
    assert not transfers


@pytest.mark.parametrize("fail", ["prefix", "ack", "close"])
def test_remote_write_errors_never_rename_and_clean_only_owned_upload(tmp_path, fail):
    source = tmp_path/"archive"; source.write_bytes(b"q"*1048576)
    target = Destination(fail)
    with pytest.raises(OSError): remote(target).put(source, "/private/image.tar")
    assert not any(e[0] == "rename" for e in target.events)
    assert target.events[-1] == ("remove", "/private/image.tar.upload")


def test_exclusive_open_failure_never_deletes_an_unowned_upload(tmp_path):
    source = tmp_path/"archive"; source.write_bytes(b"q")
    target = Destination("exclusive")
    with pytest.raises(FileExistsError): remote(target).put(source, "/private/image.tar")
    assert target.events == [("open", "/private/image.tar.upload", "xw")]


def test_small_secret_bytes_keep_original_single_write_contract():
    target = Destination()
    remote(target).put(b"qa-only-private-bytes", "/private/config", mode=0o600)
    assert target.content == b"qa-only-private-bytes"
    assert not any(e[0] == "pipeline" for e in target.events)


@pytest.mark.parametrize("queued_error", [False, True])
def test_native_paramiko_socketpair_upload_and_queued_error_drain(tmp_path, queued_error):
    import os
    import socket
    import threading
    import paramiko

    # Real SFTP protocol over an AF_UNIX socketpair: no host listener, remote
    # account, external network, daemon or persistent key is involved.
    source = tmp_path/"source.tar"; payload = b"qa-archive"*(220000)
    source.write_bytes(payload)
    final = tmp_path/"image.tar"; final.write_bytes(b"old-destination")
    events = []; writes = []
    class Auth(paramiko.ServerInterface):
        def check_auth_password(self, username, password):
            return paramiko.AUTH_SUCCESSFUL if (username, password) == ("qa", "local-only") else paramiko.AUTH_FAILED
        def check_channel_request(self, kind, chanid):
            return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED
    class Handle(paramiko.SFTPHandle):
        def chattr(self, attr):
            os.fchmod(self.writefile.fileno(), attr.st_mode)
            return paramiko.SFTP_OK
        def write(self, offset, data):
            writes.append(len(data))
            if queued_error and len(writes) == 2:
                return paramiko.SFTP_PERMISSION_DENIED
            return super().write(offset, data)
    class Files(paramiko.SFTPServerInterface):
        def filename(self, path):
            assert path in ("/image.tar.upload", "/image.tar")
            return tmp_path/path.lstrip("/")
        def open(self, path, flags, attr):
            try: descriptor = os.open(self.filename(path), flags, 0o600)
            except OSError as error: return paramiko.SFTPServer.convert_errno(error.errno)
            handle = Handle(flags)
            handle.writefile = os.fdopen(descriptor, "wb", buffering=0)
            return handle
        def posix_rename(self, before, after):
            events.append("rename"); os.replace(self.filename(before), self.filename(after))
            return paramiko.SFTP_OK
        def remove(self, path):
            events.append("remove"); self.filename(path).unlink()
            return paramiko.SFTP_OK
    first, second = socket.socketpair()
    server, client = paramiko.Transport(first), paramiko.Transport(second)
    host_key = paramiko.RSAKey.generate(2048)
    server.add_server_key(host_key)
    server.set_subsystem_handler("sftp", paramiko.SFTPServer, Files)
    thread = threading.Thread(target=lambda: server.start_server(server=Auth()), daemon=True)
    thread.start()
    try:
        client.connect(hostkey=host_key, username="qa", password="local-only")
        connection = Remote(SimpleNamespace(open_sftp=client.open_sftp_client), "qa-only")
        if queued_error:
            with pytest.raises(OSError): connection.put(source, "/image.tar")
            assert final.read_bytes() == b"old-destination"
            assert events == ["remove"]
            assert len(writes) <= 32  # No second upload window after queued error.
            assert not (tmp_path/"image.tar.upload").exists()
        else:
            connection.put(source, "/image.tar")
            assert final.read_bytes() == payload
            assert final.stat().st_mode & 0o777 == 0o600
            assert events == ["rename"]
            assert len(writes) > 32 and max(writes) <= 32768
    finally:
        client.close(); server.close(); first.close(); second.close()
        thread.join(timeout=3)
