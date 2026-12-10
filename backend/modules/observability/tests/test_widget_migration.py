"""An existing v41 database gains widget metadata without altering stored data."""

from sqlalchemy import delete, inspect, select
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.vps.schema import initialize, versions
from platform_backend.modules.observability.repository import metric_widgets
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.projects.management import ProjectService
from platform_backend.modules.identity.permissions import Principal
from platform_backend.app import create_app
from fastapi.testclient import TestClient


def test_legacy_database_creates_only_missing_widget_table(store):
    project = ProjectService(ProjectRepository(store.engine), {}).create_project(
        Principal('admin', True), 'Existing project')
    with store.engine.begin() as connection:
        metric_widgets.drop(connection)
        connection.execute(delete(versions).where(versions.c.version == 42))
    before = set(inspect(store.engine).get_table_names())
    initialize(store.engine)
    initialize(store.engine)
    after = set(inspect(store.engine).get_table_names())
    assert after - before == {metric_widgets.name}
    assert ProjectRepository(store.engine).one('projects', project.id) == project
    with store.engine.connect() as connection:
        assert connection.scalar(select(versions.c.version).where(versions.c.version == 42)) == 42
    app = create_app(store, 'test-only-control')
    with TestClient(app) as client:
        response = client.get('/api/v1/projects/' + project.id + '/observability/widgets',
            headers={'Authorization': 'Bearer test-only-control'})
    assert response.status_code == 200, response.text
    assert response.json() == []


def test_widget_migration_keeps_preexisting_widget_rows(store):
    from platform_backend.modules.observability.models import MetricWidget
    widget = MetricWidget(id='keep-widget', projectId='existing-project', revision=7,
        title='Existing widget', query='up', seconds=3600, step=60)
    payload = widget.model_dump_json()
    with store.engine.begin() as connection:
        connection.execute(metric_widgets.insert().values(id=widget.id,
            project_id=widget.projectId, revision=widget.revision, payload=payload))
        connection.execute(delete(versions).where(versions.c.version == 42))
    initialize(store.engine)
    initialize(store.engine)
    with store.engine.connect() as connection:
        actual = connection.execute(select(metric_widgets).where(metric_widgets.c.id == widget.id)).mappings().one()
        assert actual['payload'] == payload and actual['revision'] == 7
        assert connection.scalar(select(versions.c.version).where(versions.c.version == 42)) == 42
