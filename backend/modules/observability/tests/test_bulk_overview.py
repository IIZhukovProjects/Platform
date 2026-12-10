"""Bulk monitoring stays scoped and projects only data needed by the UI."""

import json
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event

from platform_backend.api.tests.support import api, store
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.observability.alert_models import AlertDefinition

ADMIN = Principal('bulk-admin', True)


@contextmanager
def capture_reads(engine):
    queries = []
    def capture(c, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith('SELECT'):
            queries.append(statement)
    event.listen(engine, 'before_cursor_execute', capture)
    try:
        yield queries
    finally:
        event.remove(engine, 'before_cursor_execute', capture)


@pytest.fixture
def monitoring(api):
    service = api.app.state.alerts
    projects = [api.app.state.projects.create_project(ADMIN, 'Private project '+str(i)) for i in range(5)]
    rules = [service.repository.save_rule(project.id, AlertDefinition(
        name='Rule '+str(i), query='sum(up{private="must-not-leak"})',
        comparison='lt', threshold=1, enabled=i != 0), 1)
        for i, project in enumerate(projects)]
    return api, service, projects, rules


def test_monitor_overview_separates_alert_and_project_and_assignment_permissions(monitoring):
    _, service, projects, rules = monitoring
    actor = Principal('mixed', False, (
        ('project', projects[0].id, ('observability.read', 'project.read')),
        ('project', projects[1].id, ('observability.alerts.receive',)),
        ('project', projects[2].id, ('project.read',)),
        ('project', projects[3].id, ('observability.alerts.manage',)),
    ))
    result = service.overview(actor)
    rows = {r.projectId: r for r in result}
    assert set(rows) == {projects[i].id for i in (0, 1, 3)}
    assert rows[projects[0].id].projectName == projects[0].name
    assert rows[projects[0].id].assignment.projectId == projects[0].id
    assert not rows[projects[0].id].alerts[0].enabled
    for i in (1, 3):
        assert rows[projects[i].id].projectName == projects[i].id
        assert rows[projects[i].id].assignment is None
    for i in (0, 1, 3):
        assert [a.id for a in rows[projects[i].id].alerts] == [rules[i].id]
        assert rows[projects[i].id].alerts[0].projectId == projects[i].id
    raw = json.dumps([r.model_dump(mode='json') for r in result])
    assert 'must-not-leak' not in raw and 'threshold' not in raw and 'intervalSeconds' not in raw
    assert projects[1].name not in raw and projects[3].name not in raw
    assert service.overview(Principal('revoked', False)) == []
    all_rows = service.overview(Principal('platform-monitor', False, (('platform', None, ('observability.read',)),)))
    assert len(all_rows) == 5
    assert all(r.projectName == r.projectId and r.assignment is not None for r in all_rows)


def test_monitor_overview_is_two_sql_reads_and_works_with_single_connection(monitoring, monkeypatch):
    _, service, projects, _ = monitoring
    original = service.repository.engine
    engine = create_engine(original.url, pool_size=1, max_overflow=0, pool_timeout=.05)
    monkeypatch.setattr(service.repository, 'engine', engine)
    monkeypatch.setattr(service.zones.projects, 'engine', engine)
    try:
        with capture_reads(engine) as queries:
            result = service.overview(ADMIN)
        assert len(result) == len(projects)
        assert len(queries) == 2, queries
        assert 'query' not in type(result[0].alerts[0]).model_fields
        assert not any('advisory' in q or 'FOR UPDATE' in q.upper() for q in queries)
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


def test_monitor_route_requires_auth_and_matches_compact_service_contract(monitoring):
    api, service, _, _ = monitoring
    response = api.get('/api/v1/observability/projects')
    assert response.status_code == 200, response.text
    assert response.json() == [r.model_dump(mode='json') for r in service.overview(ADMIN)]
    with TestClient(api.app) as anonymous:
        assert anonymous.get('/api/v1/observability/projects').status_code == 401
