"""Native adapter dispatch; the worker is shared by all storage engines."""

from platform_backend.common.errors import DomainError
from .postgresql import PostgreSQLBrowser
from .s3 import S3Browser
from .valkey import ValkeyBrowser


class BrowserRegistry:
    def __init__(self, networks):
        self.adapters = {
            "postgresql-database": PostgreSQLBrowser(networks),
            "s3-bucket": S3Browser(networks),
            "kv-namespace": ValkeyBrowser(networks),
        }

    def execute(self, connection, resource, credential, action, request, cancelled):
        adapter = self.adapters.get(resource.kind)
        if adapter is None:
            raise DomainError("invalid_input", "Unsupported resource kind")
        return adapter.execute(
            connection, resource, credential, action, request, cancelled
        )
