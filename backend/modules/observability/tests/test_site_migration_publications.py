from types import SimpleNamespace
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.observability.site_migration_publications import GrafanaPublications


def fixture(nodes=None):
    backend = {'id': 'grafana', 'projectId': 'protected', 'replicas': [{'id': 'g', 'vpsId': 'target', 'port': 3000}]}
    spec = {'backends': [backend], 'routes': []}
    pool = SimpleNamespace(id='pool', revision=3, spec=SimpleNamespace(model_dump=lambda **kw: spec, nodes=[SimpleNamespace(vpsId='edge')]))
    provider = object.__new__(GrafanaPublications)
    provider.check = lambda: None
    provider.traffic = SimpleNamespace(get=lambda *args: pool, deployments=lambda *args: nodes or [])
    publication = {'poolId': 'pool', 'revision': 1, 'backend': {'id': 'grafana', 'projectId': 'protected'}, 'replicas': [{'id': 'g', 'vpsId': 'source', 'port': 3000}], 'routes': []}
    return provider, publication, spec


def test_publication_requires_all_enabled_edge_nodes():
    for nodes in ([], [SimpleNamespace(vpsId='old-edge', enabled=True)]):
        provider, publication, _ = fixture(nodes)
        with pytest.raises(DomainError, match='incomplete'):
            provider.reconcile(None, {'sourceVpsId': 'source', 'targetVpsId': 'target'}, [publication])


def test_publication_does_not_accept_old_desired_revision():
    provider, publication, _ = fixture([SimpleNamespace(vpsId='edge', enabled=True, status='succeeded', appliedRevision=3, desiredRevision=2)])
    assert provider.reconcile(None, {'sourceVpsId': 'source', 'targetVpsId': 'target'}, [publication]) is False


def test_publication_rejects_repurposed_backend_before_native_effect():
    provider, publication, spec = fixture()
    spec['backends'][0]['projectId'] = 'another-project'
    with pytest.raises(DomainError, match='ownership'):
        provider.reconcile(None, {'sourceVpsId': 'source', 'targetVpsId': 'target'}, [publication])
