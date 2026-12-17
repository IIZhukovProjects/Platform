import json
from sqlalchemy import create_engine, insert

from platform_backend.modules.observability.migration import host_consumers, transfer_requirements
from platform_backend.modules.observability.repository import zones, deployments, collectors
from platform_backend.modules.observability.monitoring_repository import monitoring
from platform_backend.modules.vps.repository import hosts


def test_inventory_retains_disabled_collectors_and_failed_site_ownership():
    engine = create_engine('sqlite://')
    for table in (hosts, zones, deployments, collectors, monitoring):
        table.create(engine)
    with engine.begin() as c:
        c.execute(insert(hosts).values(id='source', name='Source'))
        c.execute(insert(zones).values(id='zone', name='Zone', payload=json.dumps({
            'primary': {'vpsId': 'source'}, 'recovery': {'vpsId': 'other'}, 'revision': 7,
        })))
        c.execute(insert(deployments).values(id=1, zone_id='zone', site='recovery',
                  host_id='source', mesh_ip='10.77.0.2', generation=3, credential='secret-not-to-expose'))
        c.execute(insert(collectors).values(host_id='source', zone_id='zone',
                  enabled=0, generation=4))
        c.execute(insert(monitoring).values(zone_id='zone', credential='private',
                  payload=json.dumps({'vpsId': 'source', 'revision': 9})))
        items = host_consumers(c, 'source')
        assert len(items) == 4
        assert {i['kind'] for i in items} == {
            'observability-placement', 'observability-site',
            'observability-collector', 'observability-evaluator',
        }
        assert next(i for i in items if i['kind'] == 'observability-collector')['enabled'] is False
        assert 'secret-not-to-expose' not in json.dumps(items)
        assert 'private' not in json.dumps(items)
        assert host_consumers(c, 'empty') == []


def test_no_redeploy_claims_lossless_transfer():
    for kind in ('observability-site', 'observability-collector', 'observability-evaluator'):
        requirement = transfer_requirements({'kind': kind})
        assert requirement['blockers']
        assert requirement['preserveHistory'] is True
        assert requirement['preserveQueues'] is True
    site = transfer_requirements({'kind': 'observability-site'})
    assert 'volume-grafana' in site['directories']
    assert 'volume-otlp-journal' in site['directories']
    evaluator = transfer_requirements({'kind': 'observability-evaluator'})
    assert 'volume-alertmanager' in evaluator['directories']
