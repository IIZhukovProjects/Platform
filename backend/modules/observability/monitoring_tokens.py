"""Telegram credentials belong to the Platform project and the native worker."""

from sqlalchemy import select

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.projects.repository import ProjectRepository, projects
from platform_backend.modules.secrets.repository import SecretRecords, SecretRepository
from platform_backend.modules.secrets.service import SecretService, reference_secret

from .alerts import TOKEN


def validate_reference(connection, actor, project, secret_id):
    if not project or connection.scalar(select(projects.c.slug).where(projects.c.id == project)) != "platform":
        raise DomainError("invalid_input", "Telegram token reference requires the Platform project")
    return reference_secret(SecretRecords(connection), actor, secret_id, project=project)


def worker_actor(project):
    return Principal("service:observability-telegram", False, (("project", project, ("secret.reveal",)),))


def reference_delivery_enabled(config):
    return bool(
        getattr(config, "telegramTokenSecretRef", None) and config.enabled and config.telegramEnabled
        and not config.telegramEnablePendingRevision
    )


def current_version(store, config):
    if not reference_delivery_enabled(config):
        return None
    with SecretRepository(store.engine).read_transaction() as records:
        try:
            return validate_reference(
                records.connection, worker_actor(config.platformProjectId),
                config.platformProjectId, config.telegramTokenSecretRef,
            ).currentVersion
        except DomainError:
            return None


def reveal_token(store, config):
    """Resolve the current version under the same authority barrier as its audit."""
    if not reference_delivery_enabled(config):
        raise DomainError("forbidden", "Telegram credential delivery is paused")
    project = config.platformProjectId
    actor = worker_actor(project)
    repository = SecretRepository(store.engine)
    with repository.transaction() as records:
        secret = validate_reference(records.connection, actor, project, config.telegramTokenSecretRef)
        if secret.currentVersion != config.telegramSecretVersion:
            raise DomainError("conflict", "Telegram credential changed before dispatch")
        service = SecretService(
            repository, ProjectRepository(store.engine), EncryptedSecretStorage(store.config, store.cipher),
        )
        resolved = service.reveal(actor, secret.id, secret.currentVersion, connection=records.connection)
    token = resolved["value"]
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise DomainError("unavailable", "Telegram credential has an invalid format")
    return token
