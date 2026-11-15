"""A leased compilation attempt. Failed/stale attempts cannot replace published docs."""

import threading
from uuid import uuid4

from platform_backend.infrastructure.trace_jobs import consume
from platform_backend.common.errors import DomainError

from .rendering import DocumentationRenderer


class DocumentationBuilder:
    def __init__(self, repository, catalog, provider, storage, identity, renderer=None):
        self.repository, self.catalog, self.provider, self.storage = (
            repository,
            catalog,
            provider,
            storage,
        )
        self.identity = identity
        self.renderer = renderer or DocumentationRenderer()
        self.owner = uuid4().hex

    def tick(self):
        claim = self.repository.claim(self.owner)
        if claim is None:
            return False
        with consume(self.repository.engine, 'documentation.build', claim[0].id):
            return self._execute(claim)

    def _execute(self, claim):
        build, fence = claim
        stopped = threading.Event()

        def heartbeat():
            while not stopped.wait(15):
                try:
                    if not self.repository.renew(build.id, self.owner, fence):
                        return
                except Exception:  # noqa: BLE001 - stop heartbeat; fencing prevents stale publication
                    return

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            source = self.repository.source(build.sourceId)
            if (
                source.revision != build.configRevision
                or source.requestedBuildId != build.id
            ):
                build = build.model_copy(update={"status": "superseded"})
            else:
                if not build.requestedBy.startswith("github-actions:"):
                    self.identity.principal(build.requestedBy).require(
                        "documentation.manage", (source.projectId,)
                    )
                elif build.requestedBy != "github-actions:" + source.githubRepositoryId:
                    raise DomainError("forbidden", "Repository identity changed")
                with self.catalog.transaction() as records:
                    repository = records.one(
                        "repositories", source.repositoryId
                    ).model_copy(update={"ref": "main"})
                from urllib.parse import urlsplit

                actual_name = (
                    urlsplit(repository.url).path.strip("/").removesuffix(".git")
                )
                if (
                    repository.provider != "github"
                    or actual_name.lower() != source.repositoryName.lower()
                ):
                    raise DomainError(
                        "conflict",
                        "Repository changed; update documentation configuration first",
                    )
                commit = self.provider.head(repository)
                build = build.model_copy(update={"commit": commit})
                if (
                    build.requestedCommit is not None
                    and build.requestedCommit != commit
                ):
                    build = build.model_copy(update={"status": "superseded"})
                else:
                    previous = (
                        self.repository.build(source.latestBuildId)
                        if source.latestBuildId
                        else None
                    )
                    if (
                        previous
                        and source.lastCheckedCommit == commit
                        and source.lastCheckedRevision == source.revision
                    ):
                        build = build.model_copy(
                            update={"status": "unchanged", "digest": previous.digest}
                        )
                    else:
                        files = self.provider.directory(repository, commit, source.path)
                        nav, objects, digest = self.renderer.compile(
                            source, build.id, files
                        )
                        if (
                            previous
                            and previous.digest == digest
                            and previous.configRevision == source.revision
                        ):
                            build = build.model_copy(
                                update={"status": "unchanged", "digest": digest}
                            )
                        else:
                            keys = {}
                            for name, (content, media) in objects.items():
                                suffix = {
                                    "image/png": "png",
                                    "image/jpeg": "jpg",
                                    "image/gif": "gif",
                                    "image/webp": "webp",
                                }.get(media, "html")
                                key = f"documentation/{source.id}/{build.id}/{fence}/{name}.{suffix}"
                                self.storage.put(key, content, media)
                                keys[name] = key
                            build = build.model_copy(
                                update={
                                    "status": "published",
                                    "digest": digest,
                                    "navigation": nav,
                                    "objects": keys,
                                }
                            )
        except DomainError as exc:
            build = build.model_copy(
                update={"status": "failed", "error": str(exc)[:500]}
            )
        except Exception:  # noqa: BLE001 - persisted safe failure, provider details may contain credentials
            build = build.model_copy(
                update={
                    "status": "failed",
                    "error": "Documentation build failed; check provider and S3 configuration",
                }
            )
        finally:
            stopped.set()
            thread.join(timeout=1)
        self.repository.finish(build, self.owner, fence)
        return True
