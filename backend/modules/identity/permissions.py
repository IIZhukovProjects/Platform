"""Action catalog and scope rules. Adding an action requires explicit scope support."""

from dataclasses import dataclass
from platform_backend.common.errors import DomainError

# System-wide effects never inherit project access, even on a linked/shared VPS.
PROJECT_ACTIONS = {
    "config.read", "config.publish", "config.schema.manage", "config.credentials.manage",
    "documentation.read", "documentation.manage",
    "vps.read",
    "vps.metrics.read",
    "project.read",
    "project.update",
    "project.delete",
    "project.sync",
    "application.read",
    "application.deploy",
    "data.backup.read", "data.backup.request",
    "data.cluster.read", "data.resource.read", "data.content.read",
    "data.content.write", "data.content.delete", "data.sql.read", "data.sql.write",
    "data.read",
    "data.write",
    "secret.read",
    "secret.reveal",
    "observability.read", "observability.widgets.manage",
    "observability.alerts.manage", "observability.alerts.receive",
}
PLATFORM_ACTIONS = {
    "application.delivery.configure",
    "traffic.read", "traffic.manage",
    "observability.alerts.channels.manage",
    "observability.zone.manage",
    "observability.zone.read",
    "data.infra.cancel",
    "data.placement.approve", "data.backup.manage", "data.backup-target.manage",
    "data.restore", "data.grants.manage", "data.infra.reconcile",
    "data.cluster.create", "data.cluster.manage", "data.cluster.delete",
    "data.connection.manage", "data.resource.manage", "data.bind", "data.audit.read",
    "data.connection.read", "data.backup-target.read",
    "secret.create", "secret.update", "secret.bind", "secret.delete", "secret.audit.read",
    "project.create",
    "vps.create",
    "vps.update",
    "vps.prepare",
    "vps.command",
    "vps.service-action",
    "vps.detach",
    "vps.migrate",
    "vps.connection.update",
    "vps.agent.manage",
    "vps.assign",
    "vps.audit.read",
    "vps.operations.read",
    "vps.operations.cancel",
    "terminal.create",
    "network.internet.read", "network.internet.manage", "network.internet.report",
    "network.vpn.connect",
    "network.vpn.audit.read",
    "network.read",
    "network.update",
    "identity.users.read",
    "identity.users.manage",
    "identity.roles.read",
    "identity.roles.manage",
    "identity.memberships.manage",
    "identity.invitations.manage",
    "identity.invitations.read",
    "identity.audit.read",
    "settings.read",
    "settings.update",
}
PERMISSIONS = {
    action: ["platform", "project"] for action in sorted(PROJECT_ACTIONS)
} | {action: ["platform"] for action in sorted(PLATFORM_ACTIONS)}

READ_MANAGERS = {
    "observability.zone.read": "observability.zone.manage",
    "data.connection.read": "data.connection.manage",
    "data.backup-target.read": "data.backup-target.manage",
    "identity.invitations.read": "identity.invitations.manage",
}


@dataclass(frozen=True)
class Principal:
    user_id: str
    admin: bool
    grants: tuple[tuple[str, str | None, tuple[str, ...]], ...] = ()
    session_id: str | None = None
    csrf: str | None = None

    def allows(self, permission, project_ids=()):
        if self.admin:
            return True
        return any(
            (permission in permissions or READ_MANAGERS.get(permission) in permissions)
            and (scope == "platform" or project in project_ids)
            for scope, project, permissions in self.grants
        )

    def require(self, permission, project_ids=()):
        if not self.allows(permission, project_ids):
            raise DomainError("forbidden", "Permission denied: " + permission)


def validate_role(permissions, scopes):
    if (
        not permissions
        or not scopes
        or set(permissions) - PERMISSIONS.keys()
        or set(scopes) - {"platform", "project"}
    ):
        raise DomainError("invalid_input", "Unknown permissions or scopes")
    if any(scope not in PERMISSIONS[p] for p in permissions for scope in scopes):
        raise DomainError("invalid_input", "Permission does not support this scope")
