"""Shared durable build queue; publication pointer changes only after all objects exist."""

import time
from contextlib import contextmanager
from uuid import uuid4

from platform_backend.infrastructure.trace_jobs import remember
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata
from sqlalchemy import (
    Column,
    Float,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    delete,
    insert,
    select,
    update,
    func,
    cast,
)

from .models import Build, Source

sources = Table(
    "documentation_sources",
    metadata,
    Column("id", String, primary_key=True),
    Column(
        "repository_id",
        ForeignKey("catalog_repositories.id"),
        unique=True,
        nullable=False,
    ),
    Column("payload", Text, nullable=False),
)
builds = Table(
    "documentation_builds",
    metadata,
    Column("id", String, primary_key=True),
    Column("source_id", String, nullable=False, index=True),
    Column("status", String, nullable=False),
    Column("owner", String),
    Column("lease", Float),
    Column("fence", Integer, nullable=False, default=0),
    Column("payload", Text, nullable=False),
)
TABLES = (sources, builds)


class DocumentationRepository:
    def __init__(self, engine):
        self.engine = engine

    @contextmanager
    def transaction(self):
        with self.engine.begin() as c:
            if self.engine.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                c.exec_driver_sql("SELECT pg_advisory_xact_lock(721411)")
                c.exec_driver_sql("SELECT pg_advisory_xact_lock(721460)")
            yield c

    def _source(self, c, identity):
        value = c.execute(
            select(sources.c.payload).where(sources.c.id == identity)
        ).scalar_one_or_none()
        if value is None:
            raise DomainError("not_found", "Documentation source not found")
        return Source.model_validate_json(value)

    def source(self, identity):
        with self.engine.connect() as c:
            return self._source(c, identity)

    def all(self):
        with self.engine.connect() as c:
            return [
                Source.model_validate_json(v)
                for v in c.execute(
                    select(sources.c.payload).order_by(sources.c.id)
                ).scalars()
            ]

    def save(self, source, revision=None, validate=None):
        with self.transaction() as c:
            if validate:
                validate()
            exists = c.execute(
                select(sources.c.id).where(
                    sources.c.repository_id == source.repositoryId
                )
            ).scalar_one_or_none()
            if exists:
                previous = self._source(c, exists)
                if source.id != exists or previous.revision != revision:
                    raise DomainError(
                        "revision_mismatch", "Documentation configuration changed"
                    )
                source = source.model_copy(
                    update={
                        "revision": previous.revision + 1,
                        "latestBuildId": previous.latestBuildId,
                        "requestedBuildId": None,
                    }
                )
                c.execute(
                    update(sources)
                    .where(sources.c.id == exists)
                    .values(payload=source.model_dump_json())
                )
            elif revision is not None:
                raise DomainError("not_found", "Documentation source not found")
            else:
                c.execute(
                    insert(sources).values(
                        id=source.id,
                        repository_id=source.repositoryId,
                        payload=source.model_dump_json(),
                    )
                )
            return source

    def build(self, identity):
        with self.engine.connect() as c:
            value = c.execute(
                select(builds.c.payload).where(builds.c.id == identity)
            ).scalar_one_or_none()
            if not value:
                raise DomainError("not_found", "Documentation build not found")
            return Build.model_validate_json(value)

    def history(self, source_id):
        with self.engine.connect() as c:
            if c.dialect.name == 'postgresql':
                from sqlalchemy.dialects.postgresql import JSONB
                created = cast(builds.c.payload, JSONB)['createdAt'].astext.cast(Float)
            else:
                created = func.json_extract(builds.c.payload, '$.createdAt')
            values = [
                Build.model_validate_json(v)
                for v in c.execute(
                    select(builds.c.payload).where(builds.c.source_id == source_id)
                    .order_by(created.desc(), builds.c.id.desc()).limit(100)
                ).scalars()
            ]
            return values

    def enqueue(self, identity, actor, commit=None):
        with self.transaction() as c:
            source = self._source(c, identity)
            if source.requestedBuildId:
                previous = c.execute(
                    select(builds.c.payload).where(
                        builds.c.id == source.requestedBuildId
                    )
                ).scalar_one_or_none()
                if previous:
                    previous = Build.model_validate_json(previous)
                    if (
                        previous.status in ("queued", "running")
                        and previous.requestedCommit == commit
                    ):
                        return previous
            build = Build(
                id="docbuild_" + uuid4().hex,
                sourceId=identity,
                configRevision=source.revision,
                requestedBy=actor,
                requestedCommit=commit,
                status="queued",
                createdAt=time.time(),
            )
            c.execute(
                insert(builds).values(
                    id=build.id,
                    source_id=identity,
                    status="queued",
                    fence=0,
                    payload=build.model_dump_json(),
                )
            )
            remember(c, build.id)
            source = source.model_copy(update={"requestedBuildId": build.id})
            c.execute(
                update(sources)
                .where(sources.c.id == identity)
                .values(payload=source.model_dump_json())
            )
            return build

    def remove(self, identity, revision):
        with self.transaction() as c:
            source = self._source(c, identity)
            if source.revision != revision:
                raise DomainError(
                    "revision_mismatch", "Documentation configuration changed"
                )
            if c.execute(
                select(builds.c.id).where(
                    builds.c.source_id == identity,
                    builds.c.status == "running",
                    builds.c.lease > time.time(),
                )
            ).first():
                raise DomainError(
                    "conflict",
                    "Wait for the active documentation build before deleting the source",
                )
            c.execute(delete(builds).where(builds.c.source_id == identity))
            c.execute(delete(sources).where(sources.c.id == identity))

    def claim(self, owner):
        with self.engine.connect() as c:
            if c.execute(select(builds.c.id).where(
                    (builds.c.status == "queued") | ((builds.c.status == "running")
                    & (builds.c.lease < time.time()))).limit(1)).first() is None:
                return None
        with self.transaction() as c:
            rows = (
                c.execute(
                    select(builds).where(
                        (builds.c.status == "queued")
                        | (
                            (builds.c.status == "running")
                            & (builds.c.lease < time.time())
                        )
                    )
                )
                .mappings()
                .all()
            )
            if not rows:
                return None
            row = min(
                rows, key=lambda r: Build.model_validate_json(r["payload"]).createdAt
            )
            build = Build.model_validate_json(row["payload"]).model_copy(
                update={"status": "running"}
            )
            fence = row["fence"] + 1
            c.execute(
                update(builds)
                .where(builds.c.id == build.id)
                .values(
                    status="running",
                    owner=owner,
                    lease=time.time() + 60,
                    fence=fence,
                    payload=build.model_dump_json(),
                )
            )
            return build, fence

    def renew(self, identity, owner, fence):
        with self.engine.begin() as c:
            return (
                c.execute(
                    update(builds)
                    .where(
                        builds.c.id == identity,
                        builds.c.owner == owner,
                        builds.c.fence == fence,
                        builds.c.status == "running",
                        builds.c.lease > time.time(),
                    )
                    .values(lease=time.time() + 60)
                ).rowcount
                == 1
            )

    def finish(self, build, owner, fence):
        with self.transaction() as c:
            row = (
                c.execute(select(builds).where(builds.c.id == build.id))
                .mappings()
                .one()
            )
            if (
                row["owner"] != owner
                or row["fence"] != fence
                or row["status"] != "running"
                or row["lease"] <= time.time()
            ):
                return False
            source = self._source(c, build.sourceId)
            if (
                source.revision != build.configRevision
                or source.requestedBuildId != build.id
            ):
                build = build.model_copy(update={"status": "superseded"})
            if build.status in ("published", "unchanged"):
                source = source.model_copy(
                    update={
                        "lastCheckedCommit": build.commit,
                        "lastCheckedRevision": build.configRevision,
                    }
                )
            if build.status == "published":
                source = source.model_copy(update={"latestBuildId": build.id})
            if build.status in ("published", "unchanged"):
                c.execute(
                    update(sources)
                    .where(sources.c.id == source.id)
                    .values(payload=source.model_dump_json())
                )
            build = build.model_copy(update={"finishedAt": time.time()})
            c.execute(
                update(builds)
                .where(builds.c.id == build.id)
                .values(
                    status=build.status, payload=build.model_dump_json(), lease=None
                )
            )
            return True


def repository_in_use(c, identity):
    return (
        c.execute(
            select(sources.c.id).where(sources.c.repository_id == identity)
        ).first()
        is not None
    )
