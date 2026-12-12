"""Secret management permissions are global; consumption is project scoped."""

from datetime import datetime, timezone
from uuid import uuid4
from platform_backend.common.errors import DomainError
from .models import ManagedSecret, SecretVersion, SecretAudit
from .storage import SecretStorage
from .protected_credentials import is_control_credential
from platform_backend.common.cursors import CursorCodec, principal_scope


def now():
    return datetime.now(timezone.utc)


def reference_secret(records, principal, ident, *, project=None):
    if project is not None:
        principal.require("secret.reveal", [project])
    secret = records.one(ident)
    if is_control_credential(records.connection, ident):
        raise DomainError("conflict", "Platform control credentials cannot be used by application connections")
    if project is None:
        principal.require("secret.reveal", [binding.projectId for binding in secret.bindings])
    elif not any(
        binding.projectId == project
        and not (binding.applicationId or binding.environmentId or binding.serviceId or binding.runtime)
        for binding in secret.bindings
    ):
        raise DomainError("forbidden", "Secret is not available at project scope")
    if secret.status != "active":
        raise DomainError("conflict", "Secret is archived")
    return secret


class SecretService:
    def __init__(self, repository, catalog, storage: SecretStorage, *, encrypt=None, decrypt=None):
        self.repository, self.catalog, self.storage = repository, catalog, storage
        self.cursors = CursorCodec(encrypt, decrypt) if encrypt is not None and decrypt is not None else None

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

    def page(self, principal, *, limit=100, cursor=None, search='', status=None, project_id=None):
        if type(limit) is not int or not 1 <= limit <= 200 or status not in (None, 'active', 'archived'):
            raise DomainError('invalid_input', 'Invalid secret page filters')
        if not isinstance(search, str) or len(search) > 128:
            raise DomainError('invalid_input', 'Invalid search')
        search = search.strip().lower()
        if self.cursors is None:
            raise DomainError('unavailable', 'Secret pagination is not configured')
        context = {
            'principal': principal_scope(principal),
            'search': search,
            'status': status,
            'projectId': project_id,
        }
        after = self.cursors.decode(cursor, 'secrets', context) if cursor is not None else None
        if after is not None and (
            set(after) != {'at', 'id'}
            or type(after['at']) is not int
            or not isinstance(after['id'], str)
        ):
            raise DomainError('invalid_input', 'Invalid secret cursor')
        if project_id is not None:
            # A project filter must not disclose a hidden binding on a visible secret.
            projects = [project_id] if principal.allows('secret.read', [project_id]) else []
        elif principal.allows('secret.read'):
            projects = None
        else:
            projects = sorted({
                project for scope, project, _ in principal.grants
                if scope == 'project' and project and principal.allows('secret.read', [project])
            })
        with self.repository.read_transaction() as records:
            rows = records.page(
                projects=projects, search=search, status=status, after=after, limit=limit,
            )
            more = len(rows) > limit
            rows = rows[:limit]
            # Recheck the exact existing policy and hide unrelated bindings.
            items = [
                self._visible(principal, secret) for secret, _ in rows
                if principal.allows('secret.read', [b.projectId for b in secret.bindings])
            ]
        following = None
        if more:
            last, created = rows[-1]
            following = self.cursors.encode('secrets', context, {'at': created, 'id': last.id})
        return {'items': items, 'nextCursor': following, 'hasMore': more}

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
            reference_secret(records, principal, ident)
