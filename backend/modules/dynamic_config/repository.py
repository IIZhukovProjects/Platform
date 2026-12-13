"""Persist schema targets, append-only publications and hashed workload tokens."""

from contextlib import contextmanager
import json

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    delete,
    func,
    insert,
    literal,
    select,
)

from .models import ConfigCredential, ConfigRevision, ConfigTarget
from .validation import schema_version

targets = Table(
    "dynamic_config_targets",
    metadata,
    Column("id", String, primary_key=True),
    Column("service_id", ForeignKey("catalog_services.id"), nullable=False, index=True),
    Column(
        "environment_id",
        ForeignKey("catalog_environments.id"),
        nullable=False,
        index=True,
    ),
    Column("schema_version", String, nullable=False),
    Column("payload", Text, nullable=False),
    UniqueConstraint("service_id", "environment_id", "schema_version"),
)
publications = Table(
    "dynamic_config_publications",
    metadata,
    Column("target_id", ForeignKey(targets.c.id), primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("payload", Text, nullable=False),
)
credentials = Table(
    "dynamic_config_credentials",
    metadata,
    Column("id", String, primary_key=True),
    Column("target_id", ForeignKey(targets.c.id), nullable=False, index=True),
    Column("digest", String, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("created_by", String, nullable=False),
)
deletion_archive = Table(
    "dynamic_config_deletion_archive",
    metadata,
    Column("target_id", String, primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("payload", Text, nullable=False),
    Column("deleted_by", String, nullable=False),
    Column("deleted_at", DateTime(timezone=True), nullable=False),
)
TABLES = (targets, publications, credentials, deletion_archive)


def require_no_catalog_configurations(connection, kind, identity):
    if kind not in ("services", "environments"):
        return
    column = targets.c.service_id if kind == "services" else targets.c.environment_id
    if connection.scalar(select(targets.c.id).where(column == identity).limit(1)) is not None:
        raise DomainError("conflict", "Remove unused configurations explicitly before deleting this resource")


class ConfigRecords:
    def __init__(self, connection):
        self.connection = connection

    def all(self):
        query = select(targets.c.payload).order_by(targets.c.id)
        return [
            ConfigTarget.model_validate_json(row)
            for row in self.connection.scalars(query)
        ]

    def revisions(self, identities):
        ids = tuple(dict.fromkeys(identities))
        if not ids:
            return {}
        return dict(self.connection.execute(select(publications.c.target_id,
            func.max(publications.c.revision)).where(publications.c.target_id.in_(ids))
            .group_by(publications.c.target_id)).all())

    def active_targets(self, configurations):
        if not configurations:
            return set()
        from platform_backend.modules.delivery.repository import environments, jobs, releases

        ids = {target.id for target in configurations}
        applications = {target.environmentId: target.applicationId for target in configurations}
        issued = set(self.connection.scalars(select(credentials.c.target_id).where(
            credentials.c.target_id.in_(ids)).distinct()))
        states = {ident: json.loads(payload) for ident, payload in self.connection.execute(
            select(environments.c.id, environments.c.payload).where(
                environments.c.id.in_(applications))
        )}
        busy = {ident for ident, state in states.items() if state.get("operationId") or state.get("needsAttention")}
        deployments = {ident: state["active"] for ident, state in states.items() if state.get("active")}
        deployment_ids = {active.get("deploymentId") for active in deployments.values()} - {None}
        if deployment_ids:
            query = select(jobs.c.id, jobs.c.application, jobs.c.environment, jobs.c.payload).where(
                jobs.c.id.in_(deployment_ids))
            for ident, application, environment, payload in self.connection.execute(query):
                if (deployments.get(environment, {}).get("deploymentId") != ident
                        or applications.get(environment) != application):
                    continue
                for step in json.loads(payload).get("steps", ()):
                    target = (step.get("result") or {}).get("targetId")
                    if step.get("name", "").startswith("configuration/") and target in ids:
                        issued.add(target)
        release_ids = {active.get("releaseId") for active in deployments.values()} - {None}
        manifests = {(application, ident): json.loads(payload).get("manifest") or {}
            for ident, application, payload in self.connection.execute(
                select(releases.c.id, releases.c.application, releases.c.payload).where(releases.c.id.in_(release_ids))
        )} if release_ids else {}

        deployed = set()
        for environment, active in deployments.items():
            manifest = manifests.get((applications[environment], active.get("releaseId")), {})
            components = manifest.get("components") or {}
            instances = active.get("instances")
            if not isinstance(instances, list) or any(
                not isinstance(instance, dict) or not instance.get("serviceId") for instance in instances
            ):
                # The runtime can still depend on a configuration even when an
                # old or incomplete endpoint has no catalog identity.
                busy.add(environment)
                continue
            for instance in instances:
                component = components.get(instance.get("component"))
                version = None  # An unverifiable active release protects every schema for its service.
                if isinstance(component, dict):
                    schema = component.get("schema", component.get("schema_"))
                    if schema is None or schema == {}:
                        continue
                    if isinstance(schema, dict):
                        try:
                            version = schema_version(schema)
                        except DomainError:
                            pass
                deployed.add((environment, instance.get("serviceId"), version))
        return issued | {
            target.id for target in configurations
            if target.environmentId in busy
            or (target.environmentId, target.serviceId, target.schemaVersion) in deployed
            or (target.environmentId, target.serviceId, None) in deployed
        }

    def target(self, ident):
        return self._target(select(targets.c.payload).where(targets.c.id == ident))

    def find(self, service, environment, version):
        return self._target(
            select(targets.c.payload).where(
                targets.c.service_id == service,
                targets.c.environment_id == environment,
                targets.c.schema_version == version,
            )
        )

    def _target(self, query):
        payload = self.connection.execute(query).scalar_one_or_none()
        return (
            ConfigTarget.model_validate_json(payload) if payload is not None else None
        )

    def add_target(self, target):
        self.connection.execute(
            insert(targets).values(
                id=target.id,
                service_id=target.serviceId,
                environment_id=target.environmentId,
                schema_version=target.schemaVersion,
                payload=target.model_dump_json(),
            )
        )

    def delete_target(self, ident, actor_id, deleted_at):
        columns = ("target_id", "revision", "payload", "deleted_by", "deleted_at")
        actor = literal(actor_id)
        stamp = literal(deleted_at, type_=DateTime(timezone=True))
        # Revision zero preserves the registered target and schema. Publication
        # rows start at one and are copied byte-for-byte before the live delete.
        self.connection.execute(insert(deletion_archive).from_select(columns,
            select(targets.c.id, literal(0), targets.c.payload, actor, stamp).where(targets.c.id == ident)))
        self.connection.execute(insert(deletion_archive).from_select(columns,
            select(publications.c.target_id, publications.c.revision, publications.c.payload, actor, stamp)
            .where(publications.c.target_id == ident)))
        self.connection.execute(delete(publications).where(publications.c.target_id == ident))
        self.connection.execute(delete(targets).where(targets.c.id == ident))

    def history(self, ident, *, limit=50, revision=None):
        query = select(publications.c.payload).where(publications.c.target_id == ident)
        if revision is not None:
            query = query.where(publications.c.revision == revision)
        query = query.order_by(publications.c.revision.desc()).limit(limit)
        return [
            ConfigRevision.model_validate_json(row)
            for row in self.connection.scalars(query)
        ]

    def add_revision(self, ident, revision):
        self.connection.execute(
            insert(publications).values(
                target_id=ident,
                revision=revision.revision,
                payload=revision.model_dump_json(),
            )
        )

    def credential(self, ident):
        return self.connection.execute(
            select(credentials.c.target_id, credentials.c.digest).where(
                credentials.c.id == ident
            )
        ).one_or_none()

    def credential_list(self, target):
        query = (
            select(
                credentials.c.id,
                credentials.c.created_at,
                credentials.c.created_by,
            )
            .where(credentials.c.target_id == target)
            .order_by(credentials.c.created_at.desc())
        )
        return [
            ConfigCredential(
                id=row.id, createdAt=row.created_at, createdBy=row.created_by
            )
            for row in self.connection.execute(query)
        ]

    def issue(self, target, credential, digest):
        self.connection.execute(
            insert(credentials).values(
                id=credential.id,
                target_id=target,
                digest=digest,
                created_at=credential.createdAt,
                created_by=credential.createdBy,
            )
        )

    def revoke(self, target, ident):
        result = self.connection.execute(
            delete(credentials).where(
                credentials.c.id == ident,
                credentials.c.target_id == target,
            )
        )
        if not result.rowcount:
            raise DomainError("not_found", "Configuration credential not found")


class ConfigRepository:
    def __init__(self, engine):
        self.engine = engine

    @contextmanager
    def transaction(self, *, write=False, check_delivery=False):
        with self.engine.begin() as connection:
            if write:
                if self.engine.dialect.name == "postgresql":
                    # Delivery checks and catalog writes share this order.
                    if check_delivery:
                        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721413)")
                    connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721411)")
                elif self.engine.dialect.name == "sqlite":
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
            yield ConfigRecords(connection)
