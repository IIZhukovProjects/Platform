"""Bridge observability writers to the parent pipeline's zone reservations."""
from importlib.util import find_spec
from platform_backend.common.errors import DomainError


def zone_frozen(connection, zone=None):
    name = 'platform_backend.modules.vps.migration_authority'
    # The pre-migration standalone domain package has neither this module nor
    # migration resource tables. A registered migration provider necessarily
    # imports its parent's authority from the coordinated API/worker version.
    if find_spec(name) is None:
        return False
    from platform_backend.modules.vps.migration_authority import require_zone_authority
    try:
        require_zone_authority(connection, zone)
    except DomainError as exc:
        if exc.code != 'conflict':
            raise
        return True
    return False
