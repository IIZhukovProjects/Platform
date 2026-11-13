"""PostgreSQL migration 19, optimistic configuration updates and exclusive queue claims."""

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.github import normalize_url
from platform_backend.modules.documentation.models import SourceInput
from platform_backend.modules.documentation.repository import (
    TABLES,
    DocumentationRepository,
)
from platform_backend.modules.documentation.service import DocumentationService
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.projects.service import ProjectService
from platform_backend.modules.vps.schema import initialize, versions
from sqlalchemy import create_engine, delete

from mock.documentation import MemoryStorage, Provider

pytestmark = pytest.mark.skipif(
    not os.environ.get("PLATFORM_TEST_POSTGRES_URL"),
    reason="Set PLATFORM_TEST_POSTGRES_URL",
)


def test_documentation_migration_and_replicas(tmp_path):
    engine = create_engine(os.environ["PLATFORM_TEST_POSTGRES_URL"])
    schema = "docs_test_" + uuid4().hex
    with engine.begin() as c:
        c.exec_driver_sql("CREATE SCHEMA " + schema)
    isolated = engine.execution_options(schema_translate_map={None: schema})
    # Import Store installs shared table definitions before migration.
    initialize(isolated)
    try:
        with isolated.begin() as c:
            for table in reversed(TABLES):
                table.drop(c)
            c.execute(delete(versions).where(versions.c.version == 19))
        with ThreadPoolExecutor(max_workers=3) as workers:
            list(workers.map(lambda _: initialize(isolated), range(3)))
        catalog = ProjectRepository(isolated)
        projects = ProjectService(catalog, {"github": normalize_url})
        admin = Principal("test", True)
        project = projects.create_project(admin, "Documentation")
        app = projects.add_application(
            admin,
            project.id,
            "App",
            "github",
            "https://github.com/example/docs",
            None,
            ["prod"],
        )
        service = DocumentationService(
            DocumentationRepository(isolated),
            catalog,
            Provider(),
            MemoryStorage(),
            None,
        )
        source = service.configure(admin, SourceInput(repositoryId=app.repositoryId))

        def configure(path):
            try:
                return service.configure(
                    admin,
                    SourceInput(repositoryId=app.repositoryId, path=path),
                    source.id,
                    1,
                ).revision
            except DomainError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(configure, ["docs/a", "docs/b"]))
        assert 2 in outcomes and "revision_mismatch" in outcomes
        build = service.request_build(admin, source.id)
        with ThreadPoolExecutor(max_workers=3) as workers:
            claimed = list(
                workers.map(
                    lambda owner: service.repository.claim(owner), ["a", "b", "c"]
                )
            )
        assert len([x for x in claimed if x]) == 1
        assert next(x for x in claimed if x)[0].id == build.id
    finally:
        with engine.begin() as c:
            c.exec_driver_sql("DROP SCHEMA " + schema + " CASCADE")
        engine.dispose()
