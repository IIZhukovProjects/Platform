"""Normal deploy, unlike a relocation, must run declared migrations before starting."""
from types import SimpleNamespace
import pytest
from .test_delivery import api
from .test_relocation import moving


@pytest.mark.parametrize('invoke', [True, False])
def test_deploy_migration_preview_and_execution(moving, invoke):
    m = moving
    request = {'releaseId': m.release['id']}
    plan = m.client.post(m.env + '/deployment-plans', json=request).json()
    assert plan['requiresSchemaConfirmation'] and plan['errors']
    assert plan['migrationSteps'] == ['migrate/frontend/postgres']
    blocked = m.client.post(m.env + '/deployments', json={'planId': plan['id']},
                            headers={'Idempotency-Key': 'blocked'})
    assert blocked.status_code == 409
    plan = m.client.post(m.env + '/deployment-plans', json={**request, 'schemaCompatible': True}).json()
    assert not plan['errors'] and not plan['requiresSchemaConfirmation']

    def migration(cluster, database, operation, run):
        assert (cluster, database) == ('cluster', 'db')
        if invoke:
            run({})

    m.delivery.dependencies.resources = SimpleNamespace(migration=migration)
    m.delivery.dependencies.environment = lambda *a, **kw: (
        {'UNCHANGED_BINDING': 'qa-value'}, {'postgres': ('cluster', 'db')})
    m.agents.docker_payload = lambda component, environment, resources: dict(image=component.image.reference, env=environment)
    m.delivery.dependencies.container_id = None
    response = m.client.post(m.env + '/deployments', json={'planId': plan['id']},
                             headers={'Idempotency-Key': 'confirmed'})
    assert response.status_code == 202
    assert m.worker.tick()
    op = m.client.get(m.app + '/delivery/operations/' + response.json()['id']).json()
    statuses = {s['name']: s['status'] for s in op['steps']}
    assert statuses['migrate/frontend/postgres'] == ('succeeded' if invoke else 'failed')
    if invoke:
        assert op['status'] == 'succeeded', statuses
        assert list(statuses).index('migrate/frontend/postgres') < list(statuses).index('start/frontend/0')
        assert len([e for e in m.events if e[0] == 'command' and e[3]['command']==['should-never-migrate']]) == 1
    else:
        assert op['status'] != 'succeeded'
        assert not any(e[0] == 'start' for e in m.events)
