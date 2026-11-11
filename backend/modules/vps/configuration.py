from __future__ import annotations
from platform_backend.common.errors import DomainError
from . import repository
from .access import active_host


def request_configuration(
    store, id: str, payload: dict, if_match: str, idempotency_key: str
):
    row, agent = active_host(store, id)
    latest = repository.latest_config(store, id)
    if latest is None:
        raise DomainError(
            "conflict", "Initial host configuration must be applied first"
        )
    current_spec = store.decrypt(latest["encrypted_spec"])
    if current_spec.get("dns", {}).get("serve") and (not payload["packages"]["dns"]):
        raise DomainError(
            "invalid_input", "The shared DNS hub requires the DNS package"
        )
    if (
        not payload["packages"]["wireguard"]
        or not payload["packages"]["docker"]
        or (not payload["packages"]["compose"])
    ):
        raise DomainError(
            "invalid_input",
            "This runtime profile requires Docker, Compose and WireGuard",
        )
    if payload["ingress"]["enabled"] and (not payload["packages"]["nginx"]):
        raise DomainError("invalid_input", "Ingress requires nginx package")
    return repository.enqueue_configuration(
        store, id, payload, if_match, idempotency_key
    )
