"""Reusable SSH direct-tcpip forwarding."""
import select
import socketserver
import threading

class Tunnel:
    def __init__(self, ssh_client, target):
        self.ssh_client = ssh_client
        transport = ssh_client.get_transport()
        transport.set_keepalive(15)

        class Forward(socketserver.BaseRequestHandler):
            def handle(handler):
                channel = None
                try:
                    channel = transport.open_channel(
                        "direct-tcpip", target, handler.client_address, timeout=15
                    )
                    while True:
                        ready, _, _ = select.select(
                            [handler.request, channel], [], [], 30
                        )
                        if handler.request in ready:
                            data = handler.request.recv(65536)
                            if not data:
                                break
                            channel.sendall(data)
                        if channel in ready:
                            data = channel.recv(65536)
                            if not data:
                                break
                            handler.request.sendall(data)
                except (OSError, EOFError):
                    pass
                finally:
                    if channel:
                        channel.close()

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Forward)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def active(self):
        transport = self.ssh_client.get_transport()
        return (
            self.thread.is_alive() and transport is not None and transport.is_active()
        )

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.ssh_client.close()
