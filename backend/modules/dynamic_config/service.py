"""Manage configurations and authorize runtime reads independently of user sessions."""

import re
from datetime import UTC, datetime
from hashlib import sha256
from hmac import compare_digest
from secrets import token_urlsafe
from uuid import uuid4

from platform_backend.common.errors import DomainError

from .models import (
    ConfigCredential,
    ConfigDetail,
    ConfigRevision,
    ConfigSummary,
    ConfigTarget,
)
from .validation import schema_version, validate_values

TOKEN = re.compile(r"(dcw_[0-9a-f]{32})\.([a-zA-Z0-9_-]{43})")


class ConfigService:
    def __init__(self, repository, catalog):
        self.repository = repository
        self.catalog = catalog

    def _target(self, records, actor, ident, permission="config.read"):
        target = records.target(ident)
        if target is None:
            raise DomainError("not_found", "Configuration not found")
        actor.require(permission, [target.projectId])
        return target

    def register(self, actor, service_id, environment_id, schema):
        with self.repository.transaction(write=True) as records:
            service = self.catalog.one("services", service_id, connection=records.connection)
            app = self.catalog.one("applications", service.applicationId, connection=records.connection)
            actor.require("config.schema.manage", [app.projectId])
            environment = self.catalog.one("environments", environment_id, connection=records.connection)
            if environment.applicationId != app.id:
                raise DomainError(
                    "invalid_input", "Environment belongs to another application"
                )
            version = schema_version(schema)
            target = records.find(service.id, environment.id, version)
            if target is None:
                target = ConfigTarget(
                    id="cfg_" + uuid4().hex,
                    projectId=app.projectId,
                    applicationId=app.id,
                    serviceId=service.id,
                    environmentId=environment.id,
                    schemaVersion=version,
                    schema_=schema,
                )
                records.add_target(target)
            return target

    @staticmethod
    def _usage(actor, target, revision, active):
        return dict(
            status="active" if active else "unused", revision=revision,
            canDelete=not active and actor.allows("config.schema.manage", [target.projectId]),
        )

    def list(self, actor):
        with self.repository.transaction() as records:
            targets = [t for t in records.all() if actor.allows('config.read', [t.projectId])]
            applications = self.catalog.names('applications', [t.applicationId for t in targets], connection=records.connection)
            environments = self.catalog.names('environments', [t.environmentId for t in targets], connection=records.connection)
            services = self.catalog.names('services', [t.serviceId for t in targets], connection=records.connection)
            revisions = records.revisions([t.id for t in targets])
            active = records.active_targets(targets)
            result = [ConfigSummary(id=t.id, projectId=t.projectId,
                applicationName=applications.get(t.applicationId, t.applicationId),
                environmentName=environments.get(t.environmentId, t.environmentId),
                serviceName=services.get(t.serviceId, t.serviceId),
                schemaVersion=t.schemaVersion,
                **self._usage(actor, t, revisions.get(t.id, 0), t.id in active)) for t in targets]
            return sorted(
                result,
                key=lambda item: (
                    item.applicationName,
                    item.serviceName,
                    item.environmentName,
                    item.schemaVersion,
                ),
            )

    def detail(self, actor, ident):
        with self.repository.transaction() as records:
            target = self._target(records, actor, ident)
            latest = records.history(ident, limit=1)
            return ConfigDetail(
                **target.model_dump(), published=latest[0] if latest else None,
                **self._usage(actor, target, latest[0].revision if latest else 0,
                              ident in records.active_targets([target])),
            )

    def delete(self, actor, ident, expected):
        with self.repository.transaction(write=True, check_delivery=True) as records:
            target = self._target(records, actor, ident, "config.schema.manage")
            revision = records.revisions([ident]).get(ident, 0)
            if revision != expected:
                raise DomainError("revision_mismatch", "Configuration changed; reload before deleting")
            if ident in records.active_targets([target]):
                raise DomainError("conflict", "Configuration is in use")
            records.delete_target(ident, actor.user_id, datetime.now(UTC))

    def history(self, actor, ident):
        with self.repository.transaction() as records:
            self._target(records, actor, ident)
            return records.history(ident)

    @staticmethod
    def _revision(records, ident):
        latest = records.history(ident, limit=1)
        return latest[0].revision if latest else 0

    def publish(self, actor, ident, expected, *, values=None, restore=None):
        with self.repository.transaction(write=True) as records:
            target = self._target(records, actor, ident, "config.publish")
            revision = self._revision(records, ident)
            if expected != revision:
                raise DomainError(
                    "revision_mismatch",
                    "Configuration changed; reload before publishing",
                )
            if restore is not None:
                history = records.history(ident, revision=restore)
                if not history:
                    raise DomainError("not_found", "Configuration revision not found")
                values = history[0].values
            validate_values(target.schema_, values)
            published = ConfigRevision(
                schemaVersion=target.schemaVersion,
                revision=revision + 1,
                values=values,
                createdAt=datetime.now(UTC),
                createdBy=actor.user_id,
                restoredFrom=restore,
            )
            records.add_revision(ident, published)
            return published

    def issue(self, actor, ident):
        with self.repository.transaction(write=True) as records:
            self._target(records, actor, ident, "config.credentials.manage")
            credential = ConfigCredential(
                id="dcw_" + uuid4().hex,
                createdAt=datetime.now(UTC),
                createdBy=actor.user_id,
            )
            secret = token_urlsafe(32)
            records.issue(ident, credential, sha256(secret.encode()).hexdigest())
            return credential, credential.id + "." + secret

    def credentials(self, actor, ident):
        with self.repository.transaction() as records:
            self._target(records, actor, ident, "config.credentials.manage")
            return records.credential_list(ident)

    def revoke(self, actor, ident, credential):
        with self.repository.transaction(write=True) as records:
            self._target(records, actor, ident, "config.credentials.manage")
            records.revoke(ident, credential)

    def snapshot(self, token):
        match = TOKEN.fullmatch(token)
        if not match:
            raise DomainError("unauthenticated", "Invalid configuration credential")
        with self.repository.transaction() as records:
            credential = records.credential(match[1])
            supplied = sha256(match[2].encode()).hexdigest()
            expected = credential.digest if credential else "0" * 64
            if not compare_digest(supplied, expected) or credential is None:
                raise DomainError("unauthenticated", "Invalid configuration credential")
            latest = records.history(credential.target_id, limit=1)
            if not latest:
                raise DomainError(
                    "not_found", "No configuration revision has been published"
                )
            return credential.target_id, latest[0]
