"""Bound repository reads to the authorized project without N+1 checkouts."""

import pytest
from sqlalchemy import delete, event

from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.projects.management import ProjectService
from platform_backend.modules.projects.repository import ProjectRepository, repositories
from platform_backend.modules.vps.tests.support import store


@pytest.mark.parametrize('count', [0, 1, 7])
def test_project_repositories_use_two_reads_and_preserve_scope_order(store, count):
    admin = Principal('admin', True)
    service = ProjectService(ProjectRepository(store.engine), {'github': lambda url: url})
    project = service.create_project(admin, 'Visible')
    other = service.create_project(admin, 'Private')
    for i in range(count):
        service.add_application(admin, project.id, f'App {i}', 'github',
            f'https://github.com/example/repo-{i}', None, ['prod'])
    hidden = service.add_application(admin, other.id, 'Hidden', 'github',
        'https://github.com/example/hidden', None, ['prod'])
    applications = service.applications(admin, project.id)
    expected = [service.repository.one('repositories', app.repositoryId) for app in applications]
    reader = Principal('reader', False, (('project', project.id, ('project.read',)),))
    queries = []
    def observe(c, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith('SELECT'):
            queries.append(statement)
    event.listen(store.engine, 'before_cursor_execute', observe)
    try:
        result = service.repositories(reader, project.id)
        assert result == expected
        assert len(queries) == 2
        assert hidden.repositoryId not in [repo.id for repo in result]
        with pytest.raises(DomainError) as error:
            service.repositories(reader, other.id)
        assert error.value.code == 'forbidden'
    finally:
        event.remove(store.engine, 'before_cursor_execute', observe)


def test_orphan_repository_remains_a_not_found_error(store):
    admin = Principal('admin', True)
    service = ProjectService(ProjectRepository(store.engine), {'github': lambda url: url})
    project = service.create_project(admin, 'Legacy catalog')
    app = service.add_application(admin, project.id, 'Demo', 'github',
        'https://github.com/example/demo', None, ['prod'])
    # SQLite fixture deliberately permits legacy/inconsistent foreign keys.
    with store.engine.begin() as connection:
        connection.execute(delete(repositories).where(repositories.c.id == app.repositoryId))
    with pytest.raises(DomainError) as error:
        service.repositories(admin, project.id)
    assert error.value.code == 'not_found'
