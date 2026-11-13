"""Compose production delivery services from the existing platform modules."""

from platform_backend.infrastructure.github import GitHubProvider
from platform_backend.modules.delivery.management import Delivery
from platform_backend.modules.delivery.repository import DeliveryRepository

from .dependencies import Dependencies
from .runner import GitHubSource


def service(
    store,
    projects,
    data,
    infrastructure,
    secrets,
    config,
    observability,
    traffic,
    provider=None,
):
    provider = provider or GitHubProvider(store.config)
    return Delivery(
        DeliveryRepository(store.engine),
        projects.repository,
        GitHubSource(provider),
        Dependencies(
            store, data, infrastructure, secrets, config, observability, traffic
        ),
    )
