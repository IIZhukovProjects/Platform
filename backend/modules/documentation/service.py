"""Project-scoped documentation configuration and authenticated content access."""

from uuid import uuid4
from collections import OrderedDict
from threading import Lock
from time import monotonic

from platform_backend.common.errors import DomainError

from .models import DocumentationProvider, ObjectStore, Source


class DocumentationService:
    def __init__(
        self,
        repository,
        catalog,
        provider: DocumentationProvider,
        storage: ObjectStore,
        oidc,
    ):
        self.repository, self.catalog = repository, catalog
        self.provider, self.storage, self.oidc = provider, storage, oidc
        self._objects = OrderedDict()
        self._cache_size = 0
        self._cache_lock = Lock()

    def _object(self, key):
        # Published build keys are immutable. Only bytes are cached, never ACLs
        # or publication pointers; callers must authorize before every lookup.
        with self._cache_lock:
            cached = self._objects.get(key)
            if cached and cached[0] > monotonic():
                self._objects.move_to_end(key)
                return cached[1]
        value = self.storage.get(key)
        with self._cache_lock:
            old = self._objects.pop(key, None)
            self._cache_size -= len(old[1]) if old else 0
            if len(value) <= 2 * 1024 * 1024:
                self._objects[key] = (monotonic() + 300, value)
                self._cache_size += len(value)
            while self._objects and (self._cache_size > 16 * 1024 * 1024 or len(self._objects) > 256):
                _, removed = self._objects.popitem(last=False)
                self._cache_size -= len(removed[1])
        return value

    def list(self, actor):
        return [
            s
            for s in self.repository.all()
            if actor.allows("documentation.read", (s.projectId,))
        ]

    def get(self, actor, identity, permission="documentation.read"):
        source = self.repository.source(identity)
        actor.require(permission, (source.projectId,))
        return source

    def configure(self, actor, body, identity=None, revision=None):
        with self.catalog.transaction() as records:
            repository = records.one("repositories", body.repositoryId)
            applications = records.all("applications", repository_id=body.repositoryId)
            if not applications:
                raise DomainError("not_found", "Repository application not found")
            app = applications[0]
        actor.require("documentation.manage", (app.projectId,))
        previous = (
            self.get(actor, identity, "documentation.manage") if identity else None
        )
        if previous and previous.repositoryId != body.repositoryId:
            raise DomainError("invalid_input", "Cannot change documentation repository")
        if repository.provider != "github":
            raise DomainError(
                "invalid_input", "Documentation currently supports GitHub repositories"
            )
        from urllib.parse import urlsplit

        name = urlsplit(repository.url).path.strip("/").removesuffix(".git")
        github_id = self.provider.repository_id(repository)
        source = Source(
            **body.model_dump(),
            id=identity or "docs_" + uuid4().hex,
            projectId=app.projectId,
            applicationId=app.id,
            repositoryName=name,
            githubRepositoryId=github_id,
            revision=1,
        )

        def validate_catalog():
            current = self.catalog.one("applications", source.applicationId)
            current_repository = self.catalog.one("repositories", source.repositoryId)
            if (
                current.projectId != source.projectId
                or current.repositoryId != source.repositoryId
                or current_repository.url != repository.url
            ):
                raise DomainError(
                    "conflict", "Repository changed while configuring documentation"
                )

        return self.repository.save(source, revision, validate_catalog)

    def request_build(self, actor, identity):
        self.get(actor, identity, "documentation.manage")
        return self.repository.enqueue(identity, actor.user_id)

    def remove(self, actor, identity, revision):
        self.get(actor, identity, "documentation.manage")
        self.repository.remove(identity, revision)

    def ci_status(self, identity, build_id, claims):
        build = self.repository.build(build_id)
        if (
            build.sourceId != identity
            or build.requestedCommit != claims["sha"]
            or build.requestedBy != "github-actions:" + claims["repository_id"]
        ):
            raise DomainError("not_found", "CI documentation build not found")
        return {
            "id": build.id,
            "status": build.status,
            "commit": build.commit,
            "error": build.error,
        }

    def authenticate_ci(self, identity, authorization):
        source = self.repository.source(identity)
        return self.oidc.verify(authorization, source)

    def request_ci_build(self, identity, claims):
        source = self.repository.source(identity)
        with self.catalog.transaction() as records:
            repository = records.one("repositories", source.repositoryId).model_copy(
                update={"ref": "main"}
            )
        if self.provider.head(repository) != claims["sha"]:
            raise DomainError(
                "conflict", "This push has been superseded by a newer main commit"
            )
        return self.repository.enqueue(
            identity, "github-actions:" + claims["repository_id"], claims["sha"]
        )

    def history(self, actor, identity):
        self.get(actor, identity)
        return self.repository.history(identity)

    def published(self, actor, identity, build_id=None):
        source = self.get(actor, identity)
        return self._published(source, build_id)

    def _published(self, source, build_id=None):
        selected = build_id or source.latestBuildId
        if not selected:
            raise DomainError("not_found", "Documentation is not published yet")
        build = self.repository.build(selected)
        if build.sourceId != source.id or build.status != "published":
            raise DomainError("not_found", "Published documentation build not found")
        return build

    def reader(self, actor, identity, page_id=None):
        source = self.get(actor, identity)
        requested = self.repository.build(source.requestedBuildId) if source.requestedBuildId else None
        latest = (requested.model_dump(exclude={'navigation', 'objects'}) if requested else None)
        if not source.latestBuildId:
            return dict(source=source, build=None, page=None, requestedBuild=latest)
        build = self._published(source)
        def pages(items):
            return [page for item in items for page in ([item] if item.path else []) + pages(item.children)]
        candidates = pages(build.navigation)
        selected = next((p for p in candidates if p.id == page_id), candidates[0] if candidates else None)
        page = None
        if selected:
            key = build.objects.get('page-' + selected.id)
            if not key:
                raise DomainError('not_found', 'Documentation page not found')
            page = dict(id=selected.id, buildId=build.id, commit=build.commit,
                        html=self._object(key).decode('utf-8'))
        return dict(source=source, build=build.model_dump(exclude={'objects'}),
                    page=page, requestedBuild=latest)

    def page(self, actor, identity, page_id, build_id=None):
        build = self.published(actor, identity, build_id)
        key = build.objects.get("page-" + page_id)
        if not key:
            raise DomainError("not_found", "Documentation page not found")
        return {
            "buildId": build.id,
            "commit": build.commit,
            "html": self._object(key).decode("utf-8"),
        }

    def asset(self, actor, identity, build_id, asset_id):
        build = self.published(actor, identity, build_id)
        key = build.objects.get(asset_id)
        if not key or asset_id.startswith("page-"):
            raise DomainError("not_found", "Documentation asset not found")
        # Content types are encoded by the renderer, never accepted from the request.
        media = key.rsplit(".", 1)[-1]
        types = {
            "png": "image/png",
            "jpg": "image/jpeg",
            "gif": "image/gif",
            "webp": "image/webp",
        }
        if media not in types:
            raise DomainError("not_found", "Documentation asset not found")
        return self._object(key), types[media]


from .building import DocumentationBuilder as DocumentationBuilder  # noqa: PLC0414 - public module entry point
