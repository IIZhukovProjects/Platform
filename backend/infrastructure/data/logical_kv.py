"""Provider-independent scoped KV backup without SSH or replication privileges."""

import base64
import io
import tarfile
import time
from platform_backend.common.errors import DomainError
from .valkey import ValkeyBrowser


class LogicalValkey:
    def __init__(self, networks):
        self.browser = ValkeyBrowser(networks)

    def archive(self, resources, get_connection, writer, ctx):
        index = 0
        with tarfile.open(fileobj=writer, mode="w|") as archive:
            for resource in resources:
                connection, credential = get_connection(resource)
                client = self.browser.client(connection, credential)
                prefix = (resource.name + ":").encode()
                try:
                    for key in client.scan_iter(match=resource.name + ":*", count=100):
                        ctx.check()
                        if not key.startswith(prefix):
                            continue
                        data = client.dump(key)
                        if data is None:
                            continue
                        if len(data) > 64 * 1024 * 1024:
                            raise DomainError(
                                "unavailable",
                                "External KV key exceeds the supported backup size of 64 MiB",
                            )
                        expires = client.pexpiretime(key)
                        if expires == -2:
                            continue
                        info = tarfile.TarInfo(str(index) + ".rdb")
                        index += 1
                        info.size = len(data)
                        info.pax_headers = {
                            "platform.namespace": resource.name,
                            "platform.keyBase64": base64.b64encode(
                                key[len(prefix) :]
                            ).decode(),
                            "platform.expiresMs": str(expires),
                        }
                        archive.addfile(info, io.BytesIO(data))
                finally:
                    client.close()
                    client.connection_pool.disconnect()

    def restore_archive(self, reader, get_destination, ctx):
        clients = {}
        try:
            with tarfile.open(fileobj=reader, mode="r|") as archive:
                for member in archive:
                    ctx.check()
                    if not member.isfile() or member.size > 64 * 1024 * 1024:
                        raise DomainError(
                            "unavailable", "Invalid logical KV archive entry"
                        )
                    namespace = member.pax_headers["platform.namespace"]
                    if namespace not in clients:
                        connection, credential = get_destination(namespace)
                        clients[namespace] = self.browser.client(connection, credential)
                    key = (
                        namespace.encode()
                        + b":"
                        + base64.b64decode(
                            member.pax_headers["platform.keyBase64"], validate=True
                        )
                    )
                    expires = int(member.pax_headers["platform.expiresMs"])
                    ttl = (
                        max(0, expires - int(time.time() * 1000)) if expires >= 0 else 0
                    )
                    if expires >= 0 and ttl == 0:
                        continue
                    with archive.extractfile(member) as source:
                        data = source.read()
                    clients[namespace].restore(key, ttl, data, replace=True)
        finally:
            for client in clients.values():
                client.close()
                client.connection_pool.disconnect()
