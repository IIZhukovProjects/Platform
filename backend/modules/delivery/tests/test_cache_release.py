import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql

from platform_backend.modules.delivery.repository import Records, jobs, releases


@pytest.fixture
def records():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        jobs.create(connection)
        releases.create(connection)
        yield Records(connection)
    engine.dispose()


def build(records, ident, *, application="app_one", release_application=None,
          generation=None, finished_at=None, created_at=1, status="succeeded",
          environment=None, has_release=True):
    job = {"id": ident, "kind": "build", "status": status, "createdAt": created_at}
    if generation is not None:
        job["cacheGeneration"] = generation
    if finished_at is not None:
        job["finishedAt"] = finished_at
    records.connection.execute(jobs.insert().values(
        id=ident, payload=json.dumps(job), application=application,
        environment=environment, status=status, created=created_at,
    ))
    if not has_release:
        return None
    release = {"id": "release_" + ident, "applicationId": release_application or application,
               "manifest": {"components": {"test": {"image": ident}}}}
    records.add(releases, release["id"], release, application=release["applicationId"])
    return release


def test_cache_release_filters_job_and_release_by_application(records):
    assert records.latest_cache_release("app_one") == (0, None)
    expected = build(records, "build_good", generation=2, finished_at=10)
    build(records, "build_failed", generation=99, finished_at=20, status="failed")
    build(records, "build_running", generation=99, finished_at=20, status="running")
    build(records, "deploy_succeeded", generation=99, finished_at=20, environment="env_one")
    build(records, "build_without_release", generation=99, finished_at=20, has_release=False)
    build(records, "build_wrong_release", generation=99, finished_at=20, release_application="app_two")
    build(records, "build_wrong_job", generation=99, finished_at=20,
          application="app_two", release_application="app_one")
    other = build(records, "build_other", application="app_two", generation=100, finished_at=20)

    assert records.latest_cache_release("app_one") == (2, expected)
    assert records.latest_cache_release("app_two") == (100, other)
    assert records.latest_cache_release("app_empty") == (0, None)


def test_cache_release_uses_numeric_generation_before_finish_time(records):
    build(records, "build_legacy", finished_at=50, created_at=40)
    build(records, "build_nine", generation=9, finished_at=90, created_at=70)
    ten = build(records, "build_ten", generation=10, finished_at=10)

    assert records.latest_cache_release("app_one") == (10, ten)

    large = build(records, "build_large", generation=2**31, finished_at=1)
    assert records.latest_cache_release("app_one") == (2**31, large)


@pytest.mark.parametrize("generation", [None, 5])
def test_cache_release_breaks_ties_by_finished_time_then_id(records, generation):
    build(records, "build_a", generation=generation, finished_at=20.25, created_at=6)
    expected = build(records, "build_b", generation=generation, finished_at=20.25)
    build(records, "build_y", generation=generation, finished_at=20.2, created_at=7)
    build(records, "build_z", generation=generation, created_at=8)

    assert records.latest_cache_release("app_one") == (generation or 0, expected)


def test_cache_release_postgresql_sql_projects_only_winning_release():
    dialect = postgresql.dialect()
    captured = []

    def execute(query):
        captured.append(str(query.compile(dialect=dialect, compile_kwargs={"literal_binds": True})))
        return SimpleNamespace(first=lambda: None)

    records = Records(SimpleNamespace(dialect=dialect, execute=execute))
    assert records.latest_cache_release("app_one") == (0, None)
    sql, = captured
    assert "'release_' || delivery_jobs.id" in sql
    assert "CAST(delivery_jobs.payload AS JSONB) ->> 'cacheGeneration'" in sql
    assert "CAST(delivery_jobs.payload AS JSONB) ->> 'finishedAt'" in sql
    assert "delivery_jobs.application = 'app_one'" in sql
    assert "delivery_releases.application = 'app_one'" in sql
    assert "delivery_jobs.status = 'succeeded' AND delivery_jobs.environment IS NULL" in sql
    assert "LIMIT 1" in sql
    assert sql.count("delivery_releases.payload") == 1
