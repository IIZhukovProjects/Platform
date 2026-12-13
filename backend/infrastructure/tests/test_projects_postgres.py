"""Optional real PostgreSQL migration/queue checks in an isolated disposable schema."""

from concurrent.futures import ThreadPoolExecutor
import os
import time
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, insert, select, delete, update
from platform_backend.modules.observability.personal_notifications import TABLES as NOTIFICATION_TABLES
from platform_backend.modules.vps.repository import settings as control_settings
from platform_backend.modules.vps.schema import initialize, versions
from platform_backend.modules.projects.repository import ProjectRepository, TABLES, jobs
from platform_backend.modules.projects.service import ProjectService
from platform_backend.modules.identity.service import Principal
from platform_backend.infrastructure.github import normalize_url


@pytest.mark.skipif(
    not os.environ.get("PLATFORM_TEST_POSTGRES_URL"),
    reason="Set PLATFORM_TEST_POSTGRES_URL for PostgreSQL checks",
)
@pytest.mark.parametrize("old_version", [2, 5])
def test_migration_to_6_and_parallel_claims(old_version):
    engine = create_engine(os.environ["PLATFORM_TEST_POSTGRES_URL"])
    schema = "catalog_test_" + uuid4().hex
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE SCHEMA " + schema)
    isolated = engine.execution_options(schema_translate_map={None: schema})
    try:
        initialize(isolated)
        with isolated.begin() as connection:
            connection.execute(
                insert(control_settings).values(
                    key="migration_sentinel", value="preserve", revision=0
                )
            )
            from platform_backend.modules.dynamic_config.repository import TABLES as CONFIG_TABLES
            for table in reversed(CONFIG_TABLES):
                table.drop(connection)
            # Remove newer modules before their catalog FK targets when simulating an old schema.
            for table in reversed(NOTIFICATION_TABLES):
                table.drop(connection)
            from platform_backend.modules.observability.alert_repository import TABLES as ALERT_TABLES
            for table in reversed(ALERT_TABLES):
                table.drop(connection)
            from platform_backend.modules.documentation.repository import TABLES as DOCUMENTATION_TABLES
            for table in reversed(DOCUMENTATION_TABLES):
                table.drop(connection)
            # Remove the newer data module before its catalog FK targets.
            from platform_backend.modules.data.repository import TABLES as DATA_TABLES
            from platform_backend.modules.data.infra_repository import TABLES as INFRA_TABLES
            for table in reversed(INFRA_TABLES): table.drop(connection)
            for table in reversed(DATA_TABLES):
                table.drop(connection)
            # Model a pre-catalog installation, preserving all existing platform tables.
            for name in (
                "jobs",
                "services",
                "environments",
                "applications",
                "repositories",
                "projects",
            ):
                TABLES[name][0].drop(connection)
            connection.execute(delete(versions).where(versions.c.version > old_version))
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: initialize(isolated), range(4)))
        with isolated.connect() as connection:
            assert (
                connection.execute(
                    select(control_settings.c.value).where(
                        control_settings.c.key == "migration_sentinel"
                    )
                ).scalar_one()
                == "preserve"
            )
            assert connection.execute(
                select(versions.c.version).where(versions.c.version == 6)
            ).scalars().all() == [6]
        repository = ProjectRepository(isolated)
        service = ProjectService(repository, {"github": normalize_url})
        admin = Principal("test", True)
        project = service.create_project(admin, "PG test")
        app = service.add_application(
            admin,
            project.id,
            "Backend",
            "github",
            "https://github.com/example/test",
            None,
            ["prod"],
        )
        with ThreadPoolExecutor(max_workers=4) as pool:
            enqueued = list(
                pool.map(
                    lambda _: service.synchronize(admin, app.repositoryId), range(8)
                )
            )
        assert len({job.id for job in enqueued}) == 1
        with ThreadPoolExecutor(max_workers=4) as pool:
            claimed = list(pool.map(lambda n: repository.claim(str(n)), range(4)))
        assert sum(claim is not None for claim in claimed) == 1
        first = next(claim for claim in claimed if claim)
        with isolated.begin() as connection:
            connection.execute(update(jobs).values(lease_until=time.time() - 1))
        second = repository.claim("replacement")
        assert not repository.finish(first, commit="stale", discovered=[])
        assert repository.finish(second, commit="fresh", discovered=[])
        assert repository.one("repositories", app.repositoryId).lastCommit == "fresh"
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP SCHEMA " + schema + " CASCADE")
        engine.dispose()


@pytest.mark.skipif(
    not os.environ.get("PLATFORM_TEST_POSTGRES_URL"),
    reason="Set PLATFORM_TEST_POSTGRES_URL for the migration 44 check",
)
def test_migration_44_preserves_existing_configurations_and_adds_archive():
    from platform_backend.modules.dynamic_config.repository import ConfigRepository, deletion_archive
    from platform_backend.modules.dynamic_config.service import ConfigService

    engine = create_engine(os.environ["PLATFORM_TEST_POSTGRES_URL"])
    schema = "catalog44_test_" + uuid4().hex
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE SCHEMA " + schema)
    isolated = engine.execution_options(schema_translate_map={None: schema})
    try:
        initialize(isolated)
        catalog = ProjectRepository(isolated)
        projects = ProjectService(catalog, {"github": normalize_url})
        configs = ConfigService(ConfigRepository(isolated), catalog)
        admin = Principal("migration-test", True)
        project = projects.create_project(admin, "Migration 44")
        app = projects.add_application(admin, project.id, "Application", "github",
                                       "https://github.com/example/test", None, ["prod"])
        environment, = projects.environments(admin, app.id)
        service = projects.create_service(admin, app.id, {"key": "fixture", "name": "Fixture"})
        target = configs.register(admin, service.id, environment.id, {"type": "object", "additionalProperties": False})
        published = configs.publish(admin, target.id, 0, values={})
        with isolated.begin() as connection:
            for table in reversed((*NOTIFICATION_TABLES, deletion_archive)):
                table.drop(connection)
            connection.execute(delete(versions).where(versions.c.version == 44))

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: initialize(isolated), range(2)))
        assert configs.detail(admin, target.id).published == published
        configs.delete(admin, target.id, 1)
        with isolated.connect() as connection:
            assert connection.scalar(select(versions.c.version).where(versions.c.version == 44)) == 44
            for table in NOTIFICATION_TABLES:
                assert connection.execute(select(table).limit(1)).first() is None
            archive = connection.execute(select(deletion_archive.c.revision, deletion_archive.c.deleted_by)
                .where(deletion_archive.c.target_id == target.id).order_by(deletion_archive.c.revision)).all()
            assert archive == [(0, admin.user_id), (1, admin.user_id)]
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP SCHEMA " + schema + " CASCADE")
        engine.dispose()
