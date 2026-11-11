"""Provider registry; implementations are injected by process composition."""

from platform_backend.common.errors import DomainError
from .models import RepositoryProvider


class ProviderRegistry:
    def __init__(self, providers: dict[str, RepositoryProvider]):
        self.providers = dict(providers)

    def get(self, name: str) -> RepositoryProvider:
        if name not in self.providers:
            raise DomainError("invalid_input", "Unsupported repository provider")
        return self.providers[name]
