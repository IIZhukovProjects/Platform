from platform_backend.common.errors import DomainError
from platform_backend.modules.vps import repository as vps_repository


def vps_audit_page(
    store, target_id, action, actor_kind, actor_user_id, start, end, cursor, limit
):
    if target_id and store.host(target_id) is None:
        raise DomainError("not_found", "VPS not found")
    if start and end and start > end:
        raise DomainError("invalid_input", "Invalid audit time range")
    filters = {
        "targetId": target_id,
        "action": action,
        "actorKind": actor_kind,
        "actorUserId": actor_user_id,
        "fromAt": start.timestamp() if start else None,
        "toAt": end.timestamp() if end else None,
    }
    return vps_repository.audit_page(store, filters, cursor, limit)
