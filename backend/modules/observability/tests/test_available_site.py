"""Available-site durability, authenticated fanout and retained legacy queues."""

import json
import sqlite3
import time
from email.message import Message
from io import BytesIO
from threading import BoundedSemaphore, Event
from types import SimpleNamespace

import pytest
from platform_backend.modules.observability import otlp_gateway as gateway
from platform_backend.modules.observability.otlp_journal import Journal
from platform_vps_worker.observability_collector import fanout, render_collector
from platform_vps_worker.monitoring_logs import IMAGE, render_logs
from platform_vps_worker.monitoring_bundle import render_monitoring
from platform_vps_worker.observability_bundle import render_bundle
from platform_backend.modules.vps.tests.support import store as store

KEY = bytes(range(32))
ENDPOINTS = ['http://10.77.0.1:30001', 'http://10.77.0.5:30002']


def test_available_site_cannot_be_constructed_without_durable_receipts():
    with pytest.raises(ValueError, match='durable journal'):
        gateway.GatewayServer(('127.0.0.1', 0), KEY, ingestion_mode='available-site')


def request(journal, token, *, mode='available-site', marker=True, route='/v1/logs'):
    handler = object.__new__(gateway.GatewayHandler)
    handler.server = SimpleNamespace(key=KEY, journal=journal, peer=('unavailable', 4318),
        ingestion_mode=mode, next_journal_warning=0)
    handler.path = route
    handler.headers = Message()
    for name, value in {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/x-protobuf',
                        'Content-Length': '4'}.items():
        handler.headers[name] = value
    if marker:
        handler.headers[gateway.COLLECTION_FANOUT_HEADER] = gateway.COLLECTION_FANOUT_VALUE
    if route == '/prometheus/write':
        handler.headers['Content-Encoding'] = 'snappy'
    handler.rfile = BytesIO(b'data')
    replies = []
    handler.reply = lambda status, *args, **kwargs: replies.append(status)
    handler.replicate = lambda *_: False
    return handler, replies


@pytest.mark.parametrize('kind,route', [('host', '/v1/metrics'), ('collection', '/loki/write'),
    ('collection', '/prometheus/write'), ('workload', '/v1/logs')])
def test_available_site_ack_with_peer_down_and_only_trusted_producers_skip_outbox(tmp_path, kind, route):
    journal = Journal(tmp_path / 'receipts.sqlite')
    token = (gateway.issue_host_token(KEY, 'vps1') if kind == 'host' else
        gateway.issue_collection_token(KEY, 'vps1', 'project1') if kind == 'collection' else
        gateway.issue_token(KEY, 'project1', int(time.time()) + 60))
    handler, replies = request(journal, token, route=route)
    handler.do_POST()
    assert replies == [200]
    with journal.connection() as db:
        assert db.execute('SELECT replica_due_at IS NOT NULL, delivered_at IS NULL FROM receipts').fetchone() == (kind == 'workload', 1)


@pytest.mark.parametrize('kind', ['host', 'collection', 'workload'])
def test_old_two_receipt_contract_cannot_be_bypassed_by_fanout_header(tmp_path, kind):
    journal = Journal(tmp_path / 'receipts.sqlite')
    token = (gateway.issue_host_token(KEY, 'vps1') if kind == 'host' else
        gateway.issue_collection_token(KEY, 'vps1', 'project1') if kind == 'collection' else
        gateway.issue_token(KEY, 'project1', int(time.time()) + 60))
    handler, replies = request(journal, token, mode='two-receipt')
    handler.do_POST()
    assert replies == [503]
    with journal.connection() as db:
        assert db.execute('SELECT replica_due_at IS NOT NULL FROM receipts').fetchone() == (1,)


def test_unmarked_legacy_collector_keeps_peer_obligation(tmp_path):
    journal = Journal(tmp_path / 'receipts.sqlite')
    handler, replies = request(journal, gateway.issue_host_token(KEY, 'vps1'), marker=False)
    handler.do_POST()
    assert replies == [200]
    with journal.connection() as db:
        assert db.execute('SELECT replica_due_at IS NOT NULL FROM receipts').fetchone() == (1,)


def test_queue_full_fails_closed_instead_of_acknowledging_missing_durability(tmp_path):
    journal = Journal(tmp_path / 'receipts.sqlite', size_limit=128 * 1024)
    journal.append('tenant', '/v1/logs', b'x' * 65536, replicate=True)
    handler, replies = request(journal, gateway.issue_token(KEY, 'project1', int(time.time()) + 60))
    handler.headers.replace_header('Content-Length', str(131072))
    handler.rfile = BytesIO(b'y' * 131072)
    handler.do_POST()
    assert replies == [503]
    with journal.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM receipts').fetchone() == (1,)


def test_outbox_survives_restart_local_delivery_and_pressure_cleanup(tmp_path):
    path = tmp_path / 'receipts.sqlite'
    first = Journal(path)
    ident = first.append('tenant', '/v1/logs', b'log', replicate=True)
    with first.connection() as db:
        db.execute('UPDATE receipts SET delivered_at=1')
    reopened = Journal(path)
    reopened.prune(time.time())
    with reopened.connection() as db:
        assert db.execute('SELECT id FROM receipts').fetchall() == [(ident,)]
    stop = Event()
    calls = []
    def send(*args):
        calls.append(args)
        stop.set()
        return True
    reopened.run_replication(send, stop)
    assert calls == [('tenant', '/v1/logs', b'log')]
    reopened.prune(time.time())
    with reopened.connection() as db:
        assert db.execute('SELECT id FROM receipts').fetchall() == []


def test_legacy_backlog_gets_one_freshness_origin_not_reset_by_retry_or_restart(tmp_path, monkeypatch):
    path = tmp_path / 'old.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE receipts(id TEXT PRIMARY KEY,tenant TEXT NOT NULL,route TEXT NOT NULL,'
                   'body BLOB NOT NULL,delivered_at REAL,due_at REAL NOT NULL,attempts INTEGER NOT NULL DEFAULT 0)')
        db.execute("INSERT INTO receipts VALUES('old','tenant','/v1/logs',X'00',NULL,1,100)")
    monkeypatch.setattr('platform_backend.modules.observability.otlp_journal.time.time', lambda: 1000)
    journal = Journal(path)
    assert journal.pending_age('tenant', ('/v1/logs',)) == 0
    with journal.connection() as db:
        db.execute('UPDATE receipts SET due_at=2000, attempts=101')
    monkeypatch.setattr('platform_backend.modules.observability.otlp_journal.time.time', lambda: 1121)
    assert Journal(path).pending_age('tenant', ('/v1/logs',)) == 121


def test_freshness_probe_uses_covering_index_not_receipt_body_pages(tmp_path):
    journal = Journal(tmp_path / 'receipts.sqlite')
    journal.append('tenant', '/v1/logs', b'x' * 1024 * 1024)
    with journal.connection() as db:
        plan = db.execute('EXPLAIN QUERY PLAN SELECT MIN(accepted_at) FROM receipts WHERE tenant=? '
            'AND route IN (?,?) AND delivered_at IS NULL AND rejected_at IS NULL',
            ('tenant', '/v1/logs', '/loki/write')).fetchall()
        assert any('receipts_freshness' in row[3] for row in plan), plan
        # SQLite's detailed VM proves the table cursor is never read, even when
        # its plan printer omits the word COVERING for a partial index.
        code = db.execute('EXPLAIN SELECT MIN(accepted_at) FROM receipts WHERE tenant=? '
            'AND route IN (?,?) AND delivered_at IS NULL AND rejected_at IS NULL',
            ('tenant', '/v1/logs', '/loki/write')).fetchall()
        root_page = db.execute("SELECT rootpage FROM sqlite_master WHERE name='receipts'").fetchone()[0]
        table_cursors = {row[2] for row in code if row[1] == 'OpenRead' and row[3] == root_page}
        assert not any(row[1] == 'Column' and row[2] in table_cursors for row in code), code


def test_local_delivery_is_independent_of_failing_peer_and_other_signal(tmp_path):
    journal = Journal(tmp_path / 'receipts.sqlite')
    journal.append('tenant', '/v1/logs', b'log', replicate=True)
    journal.append('tenant', '/v1/metrics', b'metric', replicate=True)
    stop = Event()
    def failed(*args):
        stop.set()
        return False
    journal.run_replication(failed, stop, route='/v1/logs')
    stop.clear()
    def forward(route, tenant, data):
        stop.set()
        return 200, b''
    journal.run('/v1/metrics', forward, stop)
    with journal.connection() as db:
        assert db.execute('SELECT route, delivered_at IS NOT NULL, replica_attempts FROM receipts ORDER BY route').fetchall() == [('/v1/logs', 0, 1), ('/v1/metrics', 1, 0)]


def test_peer_receipt_dedup_never_creates_recursive_outbox(tmp_path):
    journal = Journal(tmp_path / 'receipts.sqlite')
    ident = journal.append('tenant', '/v1/logs', b'log')
    assert journal.append('tenant', '/v1/logs', b'log') == ident
    with journal.connection() as db:
        assert db.execute('SELECT COUNT(*), replica_due_at FROM receipts').fetchone() == (1, None)


def test_query_falls_back_on_positive_stale_backlog_but_empty_success_is_valid(tmp_path, monkeypatch):
    journal = Journal(tmp_path / 'receipts.sqlite')
    tenant = gateway.tenant_id('project1')
    journal.append(tenant, '/v1/metrics', b'metric')
    handler = object.__new__(gateway.GatewayHandler)
    handler.server = SimpleNamespace(key=KEY, journal=journal, read_slots=BoundedSemaphore(1))
    handler.path = '/read/grafana/prometheus/api/v1/query?query=up'
    handler.headers = Message()
    handler.headers['Authorization'] = 'Bearer ' + gateway.issue_token(gateway.read_key(KEY), 'project1', int(time.time()) + 60)
    replies = []
    handler.reply = lambda status, *args, **kwargs: replies.append(status)
    calls = []
    monkeypatch.setattr(gateway, 'read_upstream', lambda *args: (calls.append(args) or (200, b'{"data":{"result":[]}}')))
    handler.do_GET()
    assert replies == [200] and len(calls) == 1
    with journal.connection() as db:
        db.execute('UPDATE receipts SET accepted_at=?', (time.time() - 121,))
    handler.do_GET()
    assert replies == [200, 503] and len(calls) == 1


def test_query_recovery_hold_is_shared_per_backend_without_blocking_or_empty_failure(monkeypatch):
    now = [0.0]
    gate = gateway.ReadRecoveryGate(clock=lambda: now[0])
    server = SimpleNamespace(key=KEY, journal=None, read_slots=BoundedSemaphore(1), read_recovery=gate)
    statuses = {'mimir': 200, 'loki': 200}
    calls = []
    def upstream(host, *args):
        calls.append(host)
        return statuses[host], b'{"status":"success","data":{"result":[]}}'
    monkeypatch.setattr(gateway, 'read_upstream', upstream)
    def read(signal, *, authorized=True):
        # Distinct handlers represent requests arriving through either API.
        handler = object.__new__(gateway.GatewayHandler)
        handler.server = server
        handler.path = ('/read/grafana/prometheus/api/v1/query?query=up' if signal == 'mimir'
                        else '/read/grafana/loki/loki/api/v1/query?query=%7Bservice_name%3D%22qa%22%7D')
        handler.headers = Message()
        if authorized:
            handler.headers['Authorization'] = 'Bearer ' + gateway.issue_token(
                gateway.read_key(KEY), 'project1', int(time.time()) + 60)
        replies = []
        handler.reply = lambda status, *args, **kwargs: replies.append(status)
        handler.do_GET()
        return replies[-1]
    assert read('mimir') == 503  # Startup hold, despite a successful probe.
    now[0] = 30
    assert read('mimir') == 200  # A successful empty result is healthy.
    assert read('loki') == 200
    statuses['loki'] = 503
    assert read('loki') == 503
    assert read('mimir') == 200  # Loki cannot take metrics offline.
    statuses['loki'] = 400
    assert read('loki') == 400  # Client errors cannot stand in for recovery proof.
    now[0] = 31
    statuses['loki'] = 200
    assert read('loki') == 503  # First positive recovery evidence starts hold.
    now[0] = 60.9
    assert read('loki') == 503
    now[0] = 61
    assert read('loki') == 200
    for status in (400, 404, 422):
        statuses['loki'] = status
        assert read('loki') == status  # Client errors never trigger failover.
    statuses['loki'] = 200
    assert read('loki') == 200
    before = len(calls)
    gate_before = dict(gate.states)
    assert read('mimir', authorized=False) == 401
    assert len(calls) == before and gate.states == gate_before


def test_stale_local_backlog_resets_recovery_hold_before_backend_query(tmp_path, monkeypatch):
    journal = Journal(tmp_path / 'receipts.sqlite')
    journal.append(gateway.tenant_id('project1'), '/v1/metrics', b'metric')
    now = [0.0]
    gate = gateway.ReadRecoveryGate(clock=lambda: now[0])
    now[0] = 30
    handler = object.__new__(gateway.GatewayHandler)
    handler.server = SimpleNamespace(key=KEY, journal=journal, read_slots=BoundedSemaphore(1), read_recovery=gate)
    handler.path = '/read/grafana/prometheus/api/v1/query?query=up'
    handler.headers = Message()
    handler.headers['Authorization'] = 'Bearer ' + gateway.issue_token(gateway.read_key(KEY), 'project1', int(time.time()) + 60)
    replies, calls = [], []
    handler.reply = lambda status, *args, **kwargs: replies.append(status)
    monkeypatch.setattr(gateway, 'read_upstream', lambda *args: (calls.append(args) or (200, b'{}')))
    handler.do_GET()
    assert replies == [200]
    with journal.connection() as db:
        db.execute('UPDATE receipts SET accepted_at=?', (time.time() - 121,))
    handler.do_GET()
    assert replies[-1] == 503 and len(calls) == 1
    with journal.connection() as db:
        db.execute('UPDATE receipts SET delivered_at=1')
    handler.do_GET()
    assert replies[-1] == 503  # Local drain is not an immediate failback.
    now[0] += 30
    handler.do_GET()
    assert replies[-1] == 200


def test_query_recovery_isolates_tenant_backlog_and_upstream_failure(tmp_path, monkeypatch):
    journal = Journal(tmp_path / 'receipts.sqlite')
    bad = gateway.tenant_id('bad-project')
    good = gateway.tenant_id('good-project')
    journal.append(bad, '/v1/metrics', b'metric')
    with journal.connection() as db:
        db.execute('UPDATE receipts SET accepted_at=?', (time.time() - 121,))
    now = [0.0]
    gate = gateway.ReadRecoveryGate(clock=lambda: now[0])
    now[0] = 30
    server = SimpleNamespace(key=KEY, journal=journal, read_slots=BoundedSemaphore(1), read_recovery=gate)
    statuses = {bad: 503, good: 200}
    calls = []
    def upstream(host, port, path, tenant, media_type):
        calls.append(tenant)
        return statuses[tenant], b'{}'
    monkeypatch.setattr(gateway, 'read_upstream', upstream)
    def read(project):
        handler = object.__new__(gateway.GatewayHandler)
        handler.server = server
        handler.path = '/read/grafana/prometheus/api/v1/query?query=up'
        handler.headers = Message()
        handler.headers['Authorization'] = 'Bearer ' + gateway.issue_token(gateway.read_key(KEY), project, int(time.time()) + 60)
        replies = []
        handler.reply = lambda status, *args, **kwargs: replies.append(status)
        handler.do_GET()
        return replies[-1]
    assert read('good-project') == 200
    assert read('bad-project') == 503
    assert calls == [good]  # Stale evidence is checked before backend access.
    assert read('good-project') == 200
    with journal.connection() as db:
        db.execute('UPDATE receipts SET delivered_at=1')
    assert read('bad-project') == 503  # A tenant-specific backend failure.
    assert read('good-project') == 200
    statuses[bad] = 200
    assert read('bad-project') == 503
    assert read('good-project') == 200
    now[0] += 30
    assert read('bad-project') == 200
    assert read('good-project') == 200


def test_read_recovery_state_is_bounded_lru_with_idle_expiry_and_no_new_tenant_hold():
    now = [0.0]
    gate = gateway.ReadRecoveryGate(clock=lambda: now[0], max_entries=2)
    now[0] = 30
    assert gate.observe('a', 'mimir', 200)
    assert gate.observe('b', 'mimir', 200)
    assert gate.observe('a', 'mimir', 200)
    assert gate.observe('c', 'mimir', 200)
    assert list(gate.states) == [('a', 'mimir'), ('c', 'mimir')]
    assert gate.observe('unallocated', 'loki', 400)
    assert len(gate.states) == 2
    assert not gate.observe('bad', 'mimir', 503)
    assert gate.observe('a', 'mimir', 200)
    assert list(gate.states) == [('bad', 'mimir'), ('a', 'mimir')]
    assert gate.observe('a', 'mimir', 200)
    # Evicting a failed tenant cannot erase its recovery hold; only unknown
    # entries receive a conservative hold, while known healthy ones stay up.
    assert gate.observe('d', 'mimir', 200)
    assert gate.observe('a', 'mimir', 200)
    assert not gate.observe('bad', 'mimir', 200)
    now[0] += 301
    assert gate.observe('fresh', 'tempo', 200)
    assert list(gate.states) == [('fresh', 'tempo')]


def test_collector_transition_retains_old_queue_without_marker_and_fanouts_existing_signals():
    _, text = render_collector(KEY.hex(), 'vps1', '10.77.0.1', 30001, 43190, pull=True)
    baseline = json.loads(text)
    config = json.loads(text)
    fanout(config, ENDPOINTS)
    assert config['exporters']['otlphttp'] == baseline['exporters']['otlphttp']
    assert config['extensions']['file_storage'] == baseline['extensions']['file_storage']
    assert config['receivers']['journald'] == baseline['receivers']['journald']
    assert config['receivers']['filelog/docker'] == baseline['receivers']['filelog/docker']
    for signal in ('logs', 'metrics'):
        assert config['service']['pipelines'][signal + '/legacy_drain'] == {'receivers': ['nop/drain'], 'exporters': ['otlphttp']}
        assert all('otlphttp/ha_' + site in config['service']['pipelines'][signal]['exporters'] for site in ('primary', 'recovery'))
    assert config['service']['pipelines']['metrics/containers'] == baseline['service']['pipelines']['metrics/containers']
    for site, endpoint in zip(('primary', 'recovery'), ENDPOINTS):
        exporter = config['exporters']['otlphttp/ha_' + site]
        assert exporter['endpoint'] == endpoint
        assert exporter['headers'][gateway.COLLECTION_FANOUT_HEADER] == gateway.COLLECTION_FANOUT_VALUE
        assert exporter['sending_queue']['storage'] == 'file_storage'


def test_alloy_keeps_both_old_writers_and_source_identity_while_new_writers_have_marker():
    args = (KEY.hex(), {'id': 'vps1'}, ENDPOINTS[0], [], [], None)
    old, old_service = render_logs(*args, image='10.77.0.1:5443/' + IMAGE)
    new, service = render_logs(*args, image='10.77.0.1:5443/' + IMAGE, endpoints=ENDPOINTS)
    label = 'p_' + gateway.tenant_id(gateway.INFRASTRUCTURE_SCOPE)[:16]
    text = new['logs.alloy']
    for suffix in ('', '_live'):
        block = 'loki.write "' + label + suffix + '"'
        old_block = old['logs.alloy'].split(block)[1].split('\n\n')[0]
        new_block = text.split(block)[1].split('\n\n')[0]
        assert new_block == old_block and 'Collection-Fanout' not in new_block
    assert f'forward_to = [loki.write.{label}_ha_primary.receiver, loki.write.{label}_ha_recovery.receiver]' in text
    assert text.count('X-Platform-Collection-Fanout') == 2
    assert service == old_service
    assert text.split('loki.source.docker')[1].split('loki.process')[0] == old['logs.alloy'].split('loki.source.docker')[1].split('loki.process')[0]


def test_ha_prometheus_preserves_old_writer_and_scrape_catalog_and_alertmanager_deduplicates():
    config = SimpleNamespace(vpsId='vps1', zoneId='obs_test', platformProjectId=None, platformApiVpsIds=[])
    credential = {'token': 'qa-token', 'chatId': '123', 'webPassword': 'qa-password', 'webPasswordHash': 'hash'}
    catalog = {'hosts': [], 'workloads': [], 'projects': [], 'centralSites': [
        {'site': 'primary', 'address': '10.77.0.1', 'gateway': ENDPOINTS[0]}, {'site': 'recovery', 'address': '10.77.0.5', 'gateway': ENDPOINTS[1]}]}
    primary = render_monitoring('10.77.0.1', ENDPOINTS[0], KEY.hex(), config, credential, catalog)
    secondary = render_monitoring('10.77.0.5', ENDPOINTS[1], KEY.hex(), config, credential, catalog, site='recovery', host_id='vps2')
    a, b = [json.loads(files['prometheus.json']) for files in (primary, secondary)]
    assert a['scrape_configs'] == b['scrape_configs']
    assert a['global']['external_labels'] == {'monitoring_zone': 'obs_test', 'monitoring_replica': 'primary'}
    assert b['global']['external_labels']['monitoring_replica'] == 'recovery'
    assert a['remote_write'][0]['url'] == ENDPOINTS[0] + '/prometheus/write'
    assert b['remote_write'][0]['url'] == ENDPOINTS[1] + '/prometheus/write'
    assert 'headers' not in a['remote_write'][0]  # Historical WAL keeps peer obligation.
    assert a['alerting'] == b['alerting']
    assert a['alerting']['alert_relabel_configs'] == [{'action': 'labeldrop', 'regex': 'monitoring_replica'}]
    assert a['alerting']['alertmanagers'][0]['static_configs'][0]['targets'] == ['10.77.0.1:19093', '10.77.0.5:19093']
    am = json.loads(secondary['compose.json'])['services']['alertmanager']
    assert '--cluster.peer=10.77.0.1:19094' in am['command']
    assert {p.get('protocol') for p in am['ports'] if p['target'] == 9094} == {'udp', 'tcp'}
    mimir = json.loads(render_bundle('10.77.0.5', 19001, 'qa-password', 30001, KEY.hex())['mimir.json'])
    assert mimir['limits']['ha_cluster_label'] == 'monitoring_zone'
    assert mimir['limits']['ha_replica_label'] == 'monitoring_replica'
    assert mimir['limits']['accept_ha_samples'] is True


def test_ha_renderer_preserves_existing_grafana_encryption_key_semantics_and_budget():
    primary = json.loads(render_bundle('10.77.0.1', 19001, 'qa-password', 30001, KEY.hex())['compose.json'])['services']
    recovery = json.loads(render_bundle('10.77.0.5', 19002, 'qa-password', 30002, KEY.hex(), resource_profile='recovery')['compose.json'])['services']
    # HEAD and actual existing installation have no explicit secret-key env.
    # HA must not silently rotate the key of existing SQLite-encrypted secrets.
    assert 'GF_SECURITY_SECRET_KEY' not in primary['grafana']['environment']
    assert 'GF_SECURITY_SECRET_KEY' not in recovery['grafana']['environment']
    assert primary['grafana']['mem_limit'] == recovery['grafana']['mem_limit'] == '384m'
    assert primary['grafana']['environment']['GOMEMLIMIT'] == '307MiB'
    assert recovery['grafana']['environment']['GOMEMLIMIT'] == '153MiB'
    assert primary['grafana']['volumes'] == recovery['grafana']['volumes']
    assert primary['prometheus']['mem_limit'] == '192m'
    assert recovery['prometheus']['mem_limit'] == '320m'
    assert primary['prometheus']['environment']['GOMEMLIMIT'] == '153MiB'
    assert recovery['prometheus']['environment']['GOMEMLIMIT'] == '102MiB'
    assert primary['tempo']['mem_limit'] == '2048m'
    assert recovery['tempo']['mem_limit'] == '1536m'
    assert primary['tempo']['environment']['GOMEMLIMIT'] == '1536MiB'
    assert recovery['tempo']['environment']['GOMEMLIMIT'] == '768MiB'
    assert primary['tempo']['volumes'] == recovery['tempo']['volumes']
    for services in (primary, recovery):
        gateway = services['otlp']
        assert gateway['read_only'] is True
        assert gateway['environment']['SQLITE_TMPDIR'] == '/tmp'
        assert gateway['tmpfs'] == ['/tmp:size=32m,mode=1777,noexec,nosuid,nodev']
        assert gateway['mem_limit'] == '384m'
    tempo = json.loads(render_bundle('10.77.0.1', 19001, 'qa-password', 30001, KEY.hex())['tempo.json'])
    assert tempo['compactor']['compaction']['block_retention'] == '168h'
    assert tempo['storage']['trace']['wal']['path'] == '/var/tempo/wal'
    assert tempo['querier']['max_concurrent_queries'] == 4
    assert tempo['query_frontend']['trace_by_id']['concurrent_shards'] == 4
    assert recovery['mimir']['mem_limit'] == '768m'
    assert sum(int(service['mem_limit'][:-1]) for service in recovery.values()) == 3936
    embedded = render_bundle(
        '10.77.0.5', 19002, 'qa-password', 30002, KEY.hex(),
        resource_profile='recovery', host_id='vps_two',
    )
    assert json.loads(embedded['compose.json'])['services']['host-collector']['mem_limit'] == '256m'


def ha_zone(store):
    from datetime import UTC, datetime
    from sqlalchemy import insert
    from platform_backend.modules.vps.repository import hosts
    from platform_backend.modules.observability.models import ObservabilityZone, ZonePlacement
    from platform_backend.modules.observability.repository import ZoneRepository
    second = {**store.host('vps_one'), 'id': 'vps_two', 'mesh_ip': '10.77.0.5', 'name': 'two'}
    with store.engine.begin() as c:
        c.execute(insert(hosts).values(**second))
    repo = ZoneRepository(store)
    zone = ObservabilityZone(id='obs_qa', name='QA', primary=ZonePlacement(vpsId='vps_one', failureDomain='host-a'),
        createdAt=datetime.now(UTC), status='pending')
    repo.create(zone, {'primary': store.host('vps_one')})
    return repo, zone, ZonePlacement(vpsId='vps_two', failureDomain='host-b')


def complete_jobs(store, version=20):
    from platform_backend.modules.vps.repository import jobs
    from platform_backend.modules.observability.repository import zones
    from sqlalchemy import select
    with store.engine.begin() as c:
        for job in c.execute(select(jobs)).mappings():
            payload = json.loads(job['input'])
            zone = c.scalar(select(zones.c.payload).where(zones.c.id == payload.get('zoneId')))
            mode = json.loads(zone).get('ingestionMode', 'two-receipt') if zone else 'two-receipt'
            c.execute(jobs.update().where(jobs.c.id == job['id']).values(status='succeeded',
                result=json.dumps({'bundleVersion': version, 'ingestionMode': mode})))


def test_add_recovery_preserves_primary_data_and_collector_identity_and_gates_fanout(store):
    from platform_backend.modules.observability.repository import CollectorRepository
    from platform_backend.common.errors import DomainError
    repo, zone, recovery = ha_zone(store)
    original = repo.deployment_records(zone.id)[0]
    key = repo.signing_key(zone.id)
    collectors = CollectorRepository(store)
    collector = collectors.configure(zone.id, 'vps_two', True, 0, 'service:control')
    complete_jobs(store, 19)
    with pytest.raises(DomainError, match='standalone collector'):
        repo.configure(zone.id, recovery, 'two-receipt', 1,
            {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')})
    assert repo.one(zone.id).revision == 1
    value = repo.configure(zone.id, recovery, 'available-site', 1,
        {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')})
    assert value.revision == 2 and value.primary == zone.primary
    records = repo.deployment_records(zone.id)
    assert records[0]['id'] == original['id'] and records[0]['credential'] == original['credential']
    assert repo.signing_key(zone.id) == key
    assert collectors.get('vps_two') == collector
    assert repo.fanout_endpoints(zone.id) == []
    with pytest.raises(DomainError, match='changed'):
        repo.configure(zone.id, recovery, 'available-site', 1, {})
    complete_jobs(store)
    assert repo.fanout_endpoints(zone.id) == [f"http://{r['mesh_ip']}:{30000+r['id']}" for r in records]
    collectors.prepare_fanout(collector)
    updated = collectors.get('vps_two')
    assert updated['generation'] == collector['generation'] + 1
    collectors.prepare_fanout(collector)
    assert collectors.get('vps_two') == updated
    with pytest.raises(DomainError, match='Drain'):
        repo.configure(zone.id, recovery, 'two-receipt', 2, {})


def test_legacy_version20_strict_receipt_cannot_publish_new_fanout_or_second_prometheus(store):
    from sqlalchemy import update
    from platform_backend.modules.vps.repository import jobs
    from platform_backend.modules.observability.repository import MonitoringRepository
    repo, zone, recovery = ha_zone(store)
    monitoring = MonitoringRepository(store)
    monitoring.save(zone.id, 'vps_one', None, 0, 'qa-token', '123')
    complete_jobs(store, 20)  # Mimir HA can be upgraded before changing mode.
    original = repo.deployment_records(zone.id)[0]
    assert repo.applied_result(original, store.get_job(original['job_id']))['ingestionMode'] == 'two-receipt'
    repo.configure(zone.id, recovery, 'available-site', 1,
        {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')})
    records = {row['site']: row for row in repo.deployment_records(zone.id)}
    with store.engine.begin() as connection:
        connection.execute(update(jobs).where(jobs.c.id == records['recovery']['job_id']).values(
            status='succeeded', result=json.dumps({'bundleVersion': 20, 'ingestionMode': 'available-site'})))
    assert repo.applied_version(records['primary'], store.get_job(records['primary']['job_id'])) == 20
    assert repo.fanout_endpoints(zone.id) == []
    catalog = monitoring.catalog(zone.id)
    assert len(catalog['centralSites']) == 1 and catalog['fanoutEndpoints'] == []
    configuration, credentials = monitoring.get(zone.id), monitoring.credentials(zone.id)
    files = render_monitoring('10.77.0.1', ENDPOINTS[0], repo.signing_key(zone.id), configuration, credentials, catalog)
    assert 'monitoring_replica' not in json.loads(files['prometheus.json'])['global']['external_labels']
    # Only the builder of the currently replacing gateway may provision its
    # local queues. Compose starts that collector after the new gateway.
    building = repo.fanout_endpoints(zone.id, applying_site='primary')
    assert len(building) == 2
    bundle = render_bundle('10.77.0.1', 19001, 'qa-password', 30001, '00' * 32,
        host_id='vps_one', ingestion_mode='available-site', endpoints=building)
    compose = json.loads(bundle['compose.json'])
    assert compose['services']['host-collector']['depends_on'] == {'otlp': {'condition': 'service_started'}}
    collector = json.loads(bundle['collector.json'])
    for site in ('primary', 'recovery'):
        assert collector['exporters']['otlphttp/ha_' + site]['sending_queue']['storage'] == 'file_storage'
    with store.engine.begin() as connection:
        connection.execute(update(jobs).where(jobs.c.id == records['primary']['job_id']).values(
            status='succeeded', result=json.dumps({'bundleVersion': 20, 'ingestionMode': 'available-site'})))
    assert len(repo.fanout_endpoints(zone.id)) == 2
    catalog = monitoring.catalog(zone.id)
    assert len(catalog['centralSites']) == 2
    files = render_monitoring('10.77.0.1', ENDPOINTS[0], repo.signing_key(zone.id), configuration, credentials, catalog)
    assert json.loads(files['prometheus.json'])['global']['external_labels']['monitoring_replica'] == 'primary'


def test_telegram_disable_is_not_reported_applied_until_both_sites_ack(store):
    from platform_backend.modules.observability.repository import MonitoringRepository
    from platform_backend.modules.identity.permissions import Principal
    repo, zone, recovery = ha_zone(store)
    complete_jobs(store)
    repo.configure(zone.id, recovery, 'available-site', 1,
        {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')})
    monitoring = MonitoringRepository(store)
    monitoring.save(zone.id, 'vps_one', None, 0, 'qa-token', '123')
    monitoring.set_telegram(zone.id, False, 0, Principal('qa-admin', True))
    jobs = [job for job in store.list_jobs() if job['kind'] == 'observability.telegram-delivery']
    assert {job['host_id'] for job in jobs} == {'vps_one', 'vps_two'}
    assert {json.loads(job['input'])['site'] for job in jobs} == {'primary', 'recovery'}
    assert monitoring.telegram_result(zone.id, 1, host='vps_one')
    assert monitoring.get(zone.id).telegramAppliedRevision == 0
    assert monitoring.telegram_result(zone.id, 1, 'TimeoutError', host='vps_two')
    assert monitoring.get(zone.id).telegramError == 'TimeoutError'
    assert monitoring.telegram_result(zone.id, 1, host='vps_two')
    config = monitoring.get(zone.id)
    assert config.telegramAppliedRevision == 1 and config.telegramError is None and not config.telegramEnabled


def test_ha_cannot_collapse_both_central_collectors_onto_existing_monitoring_host(store):
    from platform_backend.modules.observability.repository import MonitoringRepository
    from platform_backend.common.errors import DomainError
    repo, zone, recovery = ha_zone(store)
    complete_jobs(store)
    monitoring = MonitoringRepository(store)
    monitoring.save(zone.id, 'vps_two', None, 0, 'qa-token', '123')
    with pytest.raises(DomainError, match='different VPS'):
        repo.configure(zone.id, recovery, 'available-site', 1,
            {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')})
    assert repo.one(zone.id).revision == 1


@pytest.mark.parametrize('first_status,expected_calls', [(200, 1), (503, 2)])
def test_single_logical_query_returns_one_site_and_never_merges_empty_success(first_status, expected_calls):
    import httpx
    from platform_backend.modules.observability.project_queries import ProjectQueries
    calls = []
    def handle(request):
        calls.append(str(request.url))
        return httpx.Response(first_status if len(calls) == 1 else 200,
            json={'status': 'success', 'data': {'resultType': 'vector', 'result': []}})
    queries = ProjectQueries(None, lambda **kwargs: httpx.Client(transport=httpx.MockTransport(handle)))
    result = queries.fetch(ENDPOINTS, '/read/metrics?query=up', 'qa-token', False, gateway.JSON)
    assert result['data']['result'] == []
    assert len(calls) == expected_calls


def test_grafana_secondary_sync_uses_same_public_sso_callback_when_primary_is_down(monkeypatch):
    import httpx
    from platform_backend.common.errors import DomainError
    from platform_backend.modules.identity.permissions import Principal
    from platform_backend.modules.observability.grafana import Grafana, FLOW
    zone = SimpleNamespace(id='obs_qa', recovery=True)
    zones = SimpleNamespace(grafana_credentials=lambda actor, ident, site:
        {'url': 'http://' + site, 'username': 'qa-admin', 'password': 'qa-password'})
    service = Grafana(zones, None, 'https://platform.example', 'https://grafana.example', 'qa')
    monkeypatch.setattr(service, 'zone', lambda: zone)
    monkeypatch.setattr(service, 'organizations', lambda *args: ['infrastructure-admin'])
    monkeypatch.setattr('platform_backend.modules.observability.grafana.create_http_client', lambda **kwargs: httpx.Client())
    calls = []
    def sync(client, zone, public, *, dashboards):
        calls.append((client.base_url.host, public, dashboards))
        if client.base_url.host == 'primary':
            raise DomainError('upstream_unavailable', 'QA primary is down')
    monkeypatch.setattr(service, 'sync_organizations', sync)
    service.sync(Principal('qa-admin', True), dashboards=True)
    assert calls == [('primary', 'https://platform.example' + FLOW, True),
                     ('recovery', 'https://platform.example' + FLOW, True)]


@pytest.mark.parametrize('features,message', [
    (['observability-journal-backup'], 'preserve observability peer outbox'),
    (['observability-journal-backup', 'observability-journal-ha-outbox-v2'], 'virtual journal acceptance'),
])
def test_backup_worker_rejects_old_agent_before_any_snapshot_or_upload(store, monkeypatch, features, message):
    from platform_backend.common.errors import DomainError
    from platform_vps_worker import observability_backups as worker
    repo, zone, _ = ha_zone(store)
    complete_jobs(store)
    requests = []
    class Client:
        closed = False
        def request(self, method, path):
            requests.append((method, path))
            return {'version': 1, 'features': features}
        def close(self):
            self.closed = True
    client = Client()
    class Agents:
        def __init__(self, value):
            assert value is store
        def client(self, host):
            assert host == 'vps_one'
            return client
        def call(self, *args, **kwargs):
            pytest.fail('Old restore-capable agent must be rejected before mutations')
    monkeypatch.setattr(worker, 'AgentTasks', Agents)
    job = {'id': 'qa-job', 'host_id': 'vps_one', 'kind': 'observability.journal-backup', 'fence': 1,
           'input': json.dumps({'zoneId': zone.id, 'site': 'primary', 'target': {'vpsId': 'vps_two'}})}
    with pytest.raises(DomainError, match=message):
        worker.run_journal_job(store, job)
    assert client.closed and requests == [('GET', '/v1/data/capabilities')]


def test_zone_ha_update_http_contract_keeps_permission_and_revision_guards():
    from fastapi.testclient import TestClient
    from mock.app import create_app
    from platform_backend.modules.observability.tests.test_zones import login
    app = create_app(delay=0)
    with TestClient(app) as admin, TestClient(app) as viewer:
        login(admin, 'admin')
        login(viewer, 'viewer')
        path = '/api/v1/observability/zones'
        response = admin.post(path, json={'name': 'HA contract QA',
            'primary': {'vpsId': 'vps_hub', 'failureDomain': 'logical-host-a'}})
        assert response.status_code == 201, response.text
        zone = response.json()
        assert zone['ingestionMode'] == 'two-receipt' and zone['revision'] == 1
        complete_jobs(app.state.mock_runtime.store)
        payload = {'expectedRevision': 1, 'ingestionMode': 'available-site',
                   'recovery': {'vpsId': 'vps_lectify', 'failureDomain': 'logical-host-b'}}
        route = path + '/' + zone['id']
        assert viewer.put(route, json=payload).status_code == 403
        updated = admin.put(route, json=payload)
        assert updated.status_code == 200, updated.text
        assert updated.json()['revision'] == 2 and updated.json()['ingestionMode'] == 'available-site'
        assert updated.json()['primary'] == zone['primary']
        assert admin.put(route, json=payload).status_code == 412
        assert admin.put(route, json={**payload, 'expectedRevision': 2,
            'ingestionMode': 'unsafe-made-up-mode'}).status_code == 422


@pytest.mark.parametrize('public_endpoint', [None, 'https://platform.example/otlp/obs_qa'])
def test_runtime_uses_single_public_otlp_only_with_canonical_route_proof(monkeypatch, public_endpoint):
    from contextlib import contextmanager
    from platform_backend.modules.identity.permissions import Principal
    from platform_backend.modules.observability.zones import ZoneService
    records = SimpleNamespace(one=lambda kind, ident: {
        'applications': SimpleNamespace(projectId='project1'),
        'environments': SimpleNamespace(applicationId='app1', kind='prod'),
        'services': SimpleNamespace(applicationId='app1', discoveryStatus='found', key='backend'),
    }[kind], observability_zone=lambda project: 'obs_qa')
    @contextmanager
    def transaction():
        yield records
    rows = [dict(id=1, host_id='vps1', mesh_ip='10.77.0.1', site='primary'),
            dict(id=2, host_id='vps2', mesh_ip='10.77.0.5', site='recovery')]
    store = SimpleNamespace(network=lambda: {})
    repository = SimpleNamespace(store=store, deployment_records=lambda ident: rows,
        one=lambda ident: SimpleNamespace(recovery=True, ingestionMode='available-site'),
        signing_key=lambda ident: KEY.hex())
    calls = []
    def proof(zone, expected):
        calls.append((zone, expected))
        return public_endpoint
    monkeypatch.setattr('platform_backend.modules.traffic.repository.TrafficRepository',
        lambda value: SimpleNamespace(public_otlp_endpoint=proof))
    service = ZoneService(repository, SimpleNamespace(transaction=transaction), None, None, None)
    monkeypatch.setattr(service, '_deployment', lambda row, config: SimpleNamespace(
        otlpUrl=f"http://{row['mesh_ip']}:{30000+row['id']}", dnsName=None))
    result = service.runtime(Principal('qa-admin', True), 'app1', 'env1', 'service1')
    assert calls == [('obs_qa', {('vps1', '10.77.0.1', 30001), ('vps2', '10.77.0.5', 30002)})]
    assert result.fallbackEndpoints == ENDPOINTS
    assert result.endpoints == ([public_endpoint] if public_endpoint else []) + ENDPOINTS
    assert result.environment['OTEL_EXPORTER_OTLP_ENDPOINT'] == (public_endpoint or ENDPOINTS[0])
    assert result.environment['OTEL_EXPORTER_OTLP_HEADERS'].startswith('Authorization=Bearer%20')
