"""Secret management permissions are global; consumption is project scoped."""

from datetime import datetime, timezone
from uuid import uuid4
from platform_backend.common.errors import DomainError
from .models import ManagedSecret, SecretVersion, SecretAudit
from .storage import SecretStorage
from .protected_credentials import is_control_credential


def now():
    return datetime.now(timezone.utc)


class SecretService:
    def __init__(self, repository, catalog, storage: SecretStorage):
        self.repository, self.catalog, self.storage = repository, catalog, storage

    def _validate(self, principal, bindings):
        signatures = set()
        for binding in bindings:
            principal.require("project.update", [binding.projectId])
            self.catalog.one("projects", binding.projectId)
            if binding.applicationId:
                app = self.catalog.one("applications", binding.applicationId)
                if app.projectId != binding.projectId:
                    raise DomainError(
                        "invalid_input", "Application does not belong to project"
                    )
            for kind, ident in (
                ("environments", binding.environmentId),
                ("services", binding.serviceId),
            ):
                if (
                    ident
                    and self.catalog.one(kind, ident).applicationId
                    != binding.applicationId
                ):
                    raise DomainError(
                        "invalid_input",
                        "Binding resources belong to different applications",
                    )
            signature = (
                binding.projectId, binding.applicationId, binding.environmentId, binding.serviceId
            )
            if signature in signatures:
                raise DomainError("invalid_input", "Duplicate availability rule")
            signatures.add(signature)

    def _authorize(self, principal, secret, action):
        principal.require(action, [b.projectId for b in secret.bindings])

    def _visible(self, principal, secret):
        return secret.model_copy(
            update={
                "bindings": [
                    b
                    for b in secret.bindings
                    if principal.allows("secret.read", [b.projectId])
                ]
            }
        )

    def _audit(self, records, principal, secret, action):
        records.record(
            SecretAudit(
                id="sa_" + uuid4().hex,
                secretId=secret.id,
                actorId=principal.user_id,
                action=action,
                version=secret.currentVersion,
                createdAt=now(),
            )
        )

    def _version(self, records, principal, secret, value):
        key, ciphertext = self.storage.encrypt(secret.id, secret.currentVersion, value)
        records.add_version(
            secret.id,
            SecretVersion(
                version=secret.currentVersion,
                keyId=key,
                createdAt=now(),
                createdBy=principal.user_id,
            ),
            ciphertext,
        )

    def list(self, principal):
        with self.repository.read_transaction() as records:
            return [
                self._visible(principal, s)
                for s in records.all()
                if principal.allows("secret.read", [b.projectId for b in s.bindings])
            ]

    def get(self, principal, ident):
        with self.repository.read_transaction() as records:
            secret = records.one(ident)
            self._authorize(principal, secret, "secret.read")
            return self._visible(principal, secret)

    def create(self, principal, name, description, bindings, value, *, connection=None):
        principal.require("secret.create")
        if bindings:
            principal.require("secret.bind")
            if connection is not None:
                raise ValueError("Shared transactions support unbound secrets only")
        with self.repository.transaction(connection=connection) as records:
            self._validate(principal, bindings)
            timestamp = now()
            secret = ManagedSecret(
                id="sec_" + uuid4().hex,
                name=name,
                description=description,
                bindings=bindings,
                currentVersion=1,
                revision=1,
                createdAt=timestamp,
                updatedAt=timestamp,
                createdBy=principal.user_id,
            )
            records.save(secret, new=True)
            self._version(records, principal, secret, value)
            self._audit(records, principal, secret, "create")
            return secret

    def update(self, principal, ident, revision, changes, value=None):
        with self.repository.transaction() as records:
            secret = records.one(ident)
            action = (
                "secret.bind"
                if set(changes) == {"bindings"} and value is None
                else "secret.update"
            )
            principal.require(action)
            if "bindings" in changes:
                if changes["bindings"] and is_control_credential(records.connection,ident):
                    raise DomainError("conflict","Platform control credentials cannot be bound to applications")
                principal.require("secret.bind")
                for binding in secret.bindings:
                    principal.require("project.update", [binding.projectId])
                self._validate(principal, changes["bindings"])
            if secret.revision != revision:
                raise DomainError(
                    "revision_mismatch", "Secret changed; reload before editing"
                )
            if secret.status == "archived":
                raise DomainError("conflict", "Archived secret cannot be modified")
            updated = ManagedSecret.model_validate(
                {
                    **secret.model_dump(),
                    **changes,
                    "revision": revision + 1,
                    "currentVersion": secret.currentVersion + (value is not None),
                    "updatedAt": now(),
                }
            )
            records.save(updated)
            if value is not None:
                self._version(records, principal, updated, value)
            self._audit(
                records,
                principal,
                updated,
                "update-value" if value is not None else "update-metadata",
            )
            return updated

    def archive(self, principal, ident, revision):
        principal.require("secret.delete")
        with self.repository.transaction() as records:
            secret = records.one(ident)
            if secret.revision != revision:
                raise DomainError(
                    "revision_mismatch", "Secret changed; reload before editing"
                )
            secret = secret.model_copy(
                update={
                    "status": "archived",
                    "revision": revision + 1,
                    "updatedAt": now(),
                }
            )
            records.save(secret)
            self._audit(records, principal, secret, "archive")

    def reveal(self, principal, ident, version=None, *, connection=None):
        with self.repository.transaction(connection=connection) as records:
            secret = records.one(ident)
            self._authorize(principal, secret, "secret.reveal")
            if secret.status != "active":
                raise DomainError("conflict", "Secret is archived")
            return self._reveal(records, principal, secret, version, "reveal")

    def reveal_workload(self, principal, workload, ident, *, read_value):
        with self.repository.transaction() as records:
            secret = records.one(ident)
            if is_control_credential(records.connection,ident):
                raise DomainError("not_found","Secret not found")
            project = workload["project_id"]
            application = workload["application_id"]
            environment = workload["environment_id"]
            service = workload["service_id"]
            if secret.status != "active" or not any(
                binding.runtime
                and (binding.projectId, binding.applicationId, binding.environmentId, binding.serviceId)
                == (project, application, environment, service)
                for binding in secret.bindings
            ):
                raise DomainError("not_found", "Secret not found")
            for kind, item in (
                ("applications", application),
                ("environments", environment),
                ("services", service),
            ):
                self.catalog.one(kind, item)
            if read_value:
                return self._reveal(records, principal, secret, None, "reveal-runtime")

    def _reveal(self, records, principal, secret, version, action):
        info, ciphertext = records.encrypted(
            secret.id, version or secret.currentVersion
        )
        value = self.storage.decrypt(secret.id, info.version, info.keyId, ciphertext)
        event_secret = secret.model_copy(update={"currentVersion": info.version})
        self._audit(records, principal, event_secret, action)
        return {"value": value, "version": info.version}

    def history(self, principal, ident, audit=False):
        if audit:
            principal.require("secret.audit.read")
        with self.repository.transaction() as records:
            secret = records.one(ident)
            if not audit:
                self._authorize(principal, secret, "secret.read")
            return records.events(ident) if audit else records.versions(ident)

    def authorize_reference(self, principal, ident):
        """Binding credentials to a connection may disclose them to its endpoint."""
        with self.repository.transaction() as records:
            secret = records.one(ident)
            if is_control_credential(records.connection,ident):
                raise DomainError("conflict","Platform control credentials cannot be used by application connections")
            self._authorize(principal, secret, "secret.reveal")
            if secret.status != "active":
                raise DomainError("conflict", "Secret is archived")
