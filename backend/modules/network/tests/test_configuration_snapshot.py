"""Operator reads stay coherent without waiting for grant serialization."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
import os
import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.network.egress_repository import EgressRepository, configuration, observations
from platform_backend.modules.network.egress_service import InternetEgressService

ADMIN = Principal('configuration-test', True)


@pytest.fixture
def repository(tmp_path):
    engine = create_engine('sqlite:///'+str(tmp_path/'snapshot.sqlite'))
    configuration.create(engine); observations.create(engine)
    yield EgressRepository(engine)
    engine.dispose()


def seed(repo):
    with repo.transaction() as records:
        records.save_config(1, {'name': 'old'}, new=True)
        records.save_node({'vpsId': 'exit', 'revision': 1})


def service(repo):
    return InternetEgressService(repo, None, None, None, None)


def test_configuration_read_preserves_payload_and_requires_permission(repository):
    seed(repository)
    assert service(repository).get_configuration(ADMIN) == {
        'revision': 1, 'configuration': {'name': 'old'},
        'observations': [{'vpsId': 'exit', 'revision': 1}]}
    with pytest.raises(DomainError, match='Permission denied'):
        service(repository).get_configuration(Principal('unprivileged', False))
    # The pooled connection remains writable for the separate mutation path.
    with repository.transaction() as records:
        records.save_config(2, {'name': 'new'})
    assert service(repository).get_configuration(ADMIN)['revision'] == 2


@pytest.fixture
def postgres_repository():
    url = os.environ.get('PLATFORM_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('Set PLATFORM_TEST_POSTGRES_URL for real PostgreSQL locking')
    admin = create_engine(url)
    schema = 'config_snapshot_'+uuid4().hex
    with admin.begin() as connection:
        connection.exec_driver_sql('CREATE SCHEMA '+schema)
    engine = create_engine(admin.url.update_query_dict({'options': '-csearch_path='+schema}))
    configuration.create(engine); observations.create(engine)
    try:
        yield EgressRepository(engine)
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()


def test_postgres_operator_get_does_not_wait_for_pending_grant_writer(postgres_repository):
    repo = postgres_repository; seed(repo)
    with ThreadPoolExecutor(max_workers=1) as pool, repo.engine.connect() as writer:
        transaction = writer.begin()
        try:
            writer.exec_driver_sql('SELECT pg_advisory_xact_lock(721430)')
            writer.exec_driver_sql("UPDATE internet_configuration SET revision=2, payload='{\"name\":\"new\"}'")
            pending = pool.submit(service(repo).get_configuration, ADMIN)
            result = pending.result(timeout=2)
            # Uncommitted state is neither exposed nor used to delay this read.
            assert result['revision'] == 1 and result['configuration'] == {'name': 'old'}
            assert result['observations'] == [{'vpsId': 'exit', 'revision': 1}]
        finally:
            transaction.rollback()
    assert service(repo).get_configuration(ADMIN)['revision'] == 1


def test_postgres_snapshot_keeps_revision_and_observations_together(postgres_repository):
    repo = postgres_repository; seed(repo)
    with repo.read_snapshot() as snapshot:
        assert snapshot.config()[0] == 1
        with repo.transaction() as writer:
            writer.save_config(2, {'name': 'new'})
            writer.save_node({'vpsId': 'exit', 'revision': 2})
        assert snapshot.nodes() == [{'vpsId': 'exit', 'revision': 1}]
        assert snapshot.config() == (1, {'name': 'old'})
    fresh = service(repo).get_configuration(ADMIN)
    assert fresh['revision'] == 2
    assert fresh['observations'] == [{'vpsId': 'exit', 'revision': 2}]
    with pytest.raises(DBAPIError):
        with repo.read_snapshot() as snapshot:
            snapshot.save_config(3, {'name': 'write-not-allowed'})
    # READ ONLY / REPEATABLE READ must not leak into a later pooled writer.
    with repo.transaction() as writer:
        writer.save_config(3, {'name': 'writer'})
    assert service(repo).get_configuration(ADMIN)['revision'] == 3
