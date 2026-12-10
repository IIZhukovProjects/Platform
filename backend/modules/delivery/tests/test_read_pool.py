"""Delivery page reads must finish even with a single available DB connection."""

from sqlalchemy import create_engine

from platform_backend.modules.delivery.management import Delivery
from platform_backend.modules.delivery.repository import DeliveryRepository
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.projects.management import ProjectService
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.vps.tests.support import store


def test_listing_releases_catalog_checkout_before_delivery_transaction(store):
    admin = Principal('admin', True)
    catalog = ProjectService(ProjectRepository(store.engine), {'github': lambda url: url})
    project = catalog.create_project(admin, 'Pool test')
    app = catalog.add_application(admin, project.id, 'Demo', 'github',
        'https://github.com/example/demo', None, ['test', 'prod'])
    expected = catalog.environments(admin, app.id)
    engine = create_engine(store.engine.url, pool_size=1, max_overflow=0, pool_timeout=.05)
    try:
        delivery = Delivery(DeliveryRepository(engine), ProjectRepository(engine), None, None)
        reader = Principal('reader', False, (('project', project.id, ('application.read',)),))
        result = delivery.listing(reader, app.id)
        assert [row['id'] for row in result['environments']] == [env.id for env in expected]
        assert result['operations'] == result['releases'] == []
        assert result['canDeploy'] is result['canConfigure'] is False
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()
