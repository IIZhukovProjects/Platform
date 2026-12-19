"""Non-authoritative inventory snapshot with live controller checks at its edges."""
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import inventory_projection, authority_advisory_lock
from platform_backend.modules.vps.control_routes import transaction


def controller_projection(service, workload, build, *, deadline=None):
    from .transport_controller import current_scope
    def live_scope(connection):
        # Freeze catalog before reading controller/catalog relationships.
        authority_advisory_lock(connection, 721411)
        return current_scope(service, connection, workload)
    if service.store.engine.dialect.name != "postgresql":
        with transaction(service.store, read_authority=True) as connection:
            return build(connection, live_scope(connection))
    with transaction(service.store, read_authority=True) as connection:
        before = live_scope(connection)
    with inventory_projection(service.store.engine) as connection:
        projected = current_scope(service, connection, workload)
        result = build(connection, projected)
    with transaction(service.store, read_authority=True) as connection:
        after = live_scope(connection)
        if before != projected or after != projected:
            raise DomainError("revision_mismatch", "Controller scope changed during inventory")
        if deadline is not None and service.clock() >= deadline(result):
            raise DomainError("unavailable", "Inventory expired during authorization")
    return result


def controller_inventory(service, workload, build):
    return controller_projection(service, workload, build,
        deadline=lambda result: result["validUntil"])
