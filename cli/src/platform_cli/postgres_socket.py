"""Private local Unix socket to an assigned PostgreSQL socket over pinned SSH.

No TCP listener, new PG trust rule or remote control-encryption-key copy. The
caller supplies an already authenticated Remote with its host key verified.
The remote relay connects relative to the private socket directory: the full
native-runtime path can exceed the Unix socket sockaddr length limit.
"""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import select
import shlex
import socket
import socketserver
import tempfile
import threading


class AdminSocketError(RuntimeError):
    pass


# Only socket bytes use stdout. Errors contain neither SQL nor protocol bytes.
# No database password or encryption key is transmitted to this relay program.
RELAY = r'''
import os,select,socket,stat,sys
try:
 directory,port,uid=sys.argv[1:];uid=int(uid);port=int(port)
 assert os.path.realpath(directory)==directory
 info=os.stat(directory)
 assert stat.S_ISDIR(info.st_mode) and info.st_uid==uid and stat.S_IMODE(info.st_mode)==0o700
 os.chdir(directory)
 name='.s.PGSQL.'+str(port)
 info=os.lstat(name)
 assert stat.S_ISSOCK(info.st_mode) and info.st_uid==uid and stat.S_IMODE(info.st_mode)==0o700
 peer=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);peer.settimeout(10);peer.connect(name)
 sources=[0,peer]
 while sources:
  ready,_,_=select.select(sources,[],[],60)
  if not ready:break
  for source in ready:
   data=os.read(0,65536) if source==0 else peer.recv(65536)
   if not data:
    if source==0:
     sources.remove(0);peer.shutdown(socket.SHUT_WR);continue
    raise SystemExit(0)
   if source==0:peer.sendall(data)
   else:
    view=memoryview(data)
    while view:view=view[os.write(1,view):]
except Exception:
 sys.stderr.write('Private PostgreSQL socket relay failed\n')
 raise SystemExit(78)
'''


@contextmanager
def forward_admin_socket(remote, *, instance_id, remote_port=5432, data_uid=999):
    """Yield a private libpq host directory, virtual port 5432, until closed.

    Use a freshly created engine/client and dispose it before exiting. Actual
    target identity, database, timeline and authorization still require the
    catalog-adoption transaction; this tunnel provides transport only.
    """
    if (not isinstance(instance_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,90}', instance_id)
            or type(remote_port) is not int or not 1024 <= remote_port <= 65535
            or type(data_uid) is not int or data_uid < 0):
        raise AdminSocketError('Invalid assigned PostgreSQL socket scope')
    directory = '/var/lib/platform-agent/data-runtime/instances/' + instance_id + '/volume-pg-maintenance'
    transport = remote.client.get_transport()
    closing, lock = threading.Event(), threading.Lock()
    active = set()

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            channel = None
            try:
                channel = transport.open_session(timeout=10)
                channel.settimeout(10)
                with lock:
                    if closing.is_set():
                        return
                    active.add((channel, self.request))
                channel.exec_command(shlex.join(['python3', '-u', '-c', RELAY,
                                                 directory, str(remote_port), str(data_uid)]))
                sources = [self.request, channel]
                while sources and not closing.is_set():
                    ready, _, _ = select.select(sources, [], [], 60)
                    if not ready:
                        return
                    for source in ready:
                        block = source.recv(65536)
                        if not block:
                            if source is self.request:
                                sources.remove(self.request)
                                channel.shutdown_write()
                                continue
                            return
                        (channel if source is self.request else self.request).sendall(block)
            except Exception:
                # Never emit transport buffers or command output to a task log.
                return
            finally:
                if channel is not None:
                    with lock:
                        active.discard((channel, self.request))
                    channel.close()

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    with tempfile.TemporaryDirectory(prefix='pg-admin-', dir='/private/tmp') as local:
        os.chmod(local, 0o700)
        path = str(Path(local) / '.s.PGSQL.5432')
        with Server(path, Handler) as server:
            os.chmod(path, 0o600)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                yield local
            finally:
                closing.set()
                server.shutdown()
                with lock:
                    remaining = list(active)
                for channel, client in remaining:
                    channel.close()
                    try:
                        client.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    client.close()
                worker.join(timeout=2)
