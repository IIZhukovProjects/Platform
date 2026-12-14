import fcntl
import json
import sqlite3
import time
from contextlib import closing
from http.client import HTTPConnection
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from platform_backend.modules.observability import otlp_gateway as gateway, otlp_journal as module
from platform_backend.modules.observability.otlp_journal import Journal, ReceiptAdmissionError, open_journal


LIMITS = '{"metrics":8,"logs":12,"traces":16}'
METRICS = '/v1/metrics'
REMOTE_WRITE = '/prometheus/write'
LOGS = '/v1/logs'
TRACES = '/v1/traces'


def get_receipt(store, ident):
    with store.connection() as db:
        return db.execute('SELECT body,accepted_at,delivered_at,replica_due_at,replicated_at '
                          'FROM receipts WHERE id=?', (ident,)).fetchone()


@pytest.mark.parametrize('bad', ['', '[]', '{}', '{"metrics":true,"logs":12,"traces":16}',
    '{"metrics":8,"logs":12,"traces":7}', '{"metrics":8,"logs":12,"traces":2048}',
    '{"metrics":8,"logs":12,"traces":16,"logs":12}'])
def test_invalid_profile_leaves_no_files(tmp_path, bad):
    path = tmp_path / 'receipts.sqlite'
    with pytest.raises(ValueError), open_journal(path, bad):
        pytest.fail('invalid profile was accepted')
    assert not list(tmp_path.iterdir())


def test_opt_in_retains_live_legacy_wal_and_does_not_wait_for_legacy_writer(tmp_path, monkeypatch):
    path = tmp_path / 'receipts.sqlite'
    with open_journal(path, prepare=True) as original:
        assert isinstance(original, Journal)
        assert not path.with_name(path.name + '.signals').exists()
        ident = original.append('tenant', LOGS, b'legacy', replicate=True)
        original_row = get_receipt(original, ident)
        wal = tmp_path / 'receipts.sqlite-wal'
        db_and_wal = path.stat().st_ino, wal.stat().st_ino
        with open_journal(path, LIMITS, prepare=True) as split, original.connection() as db:
            assert db_and_wal == (path.stat().st_ino, wal.stat().st_ino)
            assert [store.max_pages * 4096 // module.MIB for store, _ in split.workers] == [2048, 8, 12, 16]
            db.execute('BEGIN IMMEDIATE')
            # Refuse any attempt to enqueue/commit a new row on legacy.
            def unexpected_legacy_write(*args, **kwargs):
                pytest.fail('new receipt tried to write to the legacy journal')
            monkeypatch.setattr(split.legacy, 'write', unexpected_legacy_write)
            assert split.append('tenant', LOGS, b'legacy', replicate=True) == (split.legacy, ident)
            for route, signal in [(METRICS, 'metrics'), (REMOTE_WRITE, 'metrics'), (LOGS, 'logs'), (TRACES, 'traces')]:
                owner, new_id = split.append('tenant', route, b'new', replicate=True)
                assert owner is split.signals[signal]
                assert get_receipt(owner, new_id)[0] == b'new'
                assert get_receipt(original, new_id) is None
                assert owner.path.with_name(owner.path.name + '-wal').exists()
            assert get_receipt(original, ident) == original_row


def test_duplicate_ownership_and_replica_confirmation_remain_exact_across_rollout(tmp_path):
    path, peer_path = tmp_path / 'site-a.sqlite', tmp_path / 'site-b.sqlite'
    with Journal(path) as old:
        legacy_id = old.append('tenant', LOGS, b'old')
    # Site B can still run the original layout during the rollout.
    with Journal(peer_path) as peer, open_journal(path, LIMITS, prepare=True) as split:
        prior = get_receipt(split.legacy, legacy_id)
        legacy = split.append('tenant', LOGS, b'old', replicate=True)
        assert legacy == (split.legacy, legacy_id)
        assert get_receipt(split.legacy, legacy_id)[:3] == prior[:3]
        assert get_receipt(split.legacy, legacy_id)[3] is not None
        modern = split.append('tenant', REMOTE_WRITE, b'timeseries', replicate=True)
        for route, body, receipt in [(LOGS, b'old', legacy), (REMOTE_WRITE, b'timeseries', modern)]:
            assert peer.append('tenant', route, body) == receipt[1]
            split.replicated(receipt)
            assert get_receipt(receipt[0], receipt[1])[4] is not None
        assert get_receipt(split.signals['logs'], legacy_id) is None
    with open_journal(peer_path, LIMITS, prepare=True) as split:
        assert split.append('tenant', REMOTE_WRITE, b'timeseries') == (split.legacy, modern[1])
        assert get_receipt(split.signals['metrics'], modern[1]) is None
        assert get_receipt(split.legacy, modern[1])[3:] == (None, None)
    with open_journal(path, LIMITS, prepare=True) as split:
        assert split.append('tenant', REMOTE_WRITE, b'timeseries')[0] is split.signals['metrics']
        assert get_receipt(split.signals['metrics'], modern[1])[4] is not None


def test_strict_freshness_uses_both_owners_and_only_the_requested_scope(tmp_path):
    path = tmp_path / 'receipts.sqlite'
    stale = time.time() - 150
    with Journal(path) as old:
        ident = old.append('tenant', REMOTE_WRITE, b'old')
        old.write('UPDATE receipts SET accepted_at=? WHERE id=?', (stale, ident))
    with open_journal(path, LIMITS, prepare=True) as split:
        logs, log_id = split.append('tenant', LOGS, b'log')
        logs.write('UPDATE receipts SET accepted_at=? WHERE id=?', (stale - 20, log_id))
        assert split.pending_age('tenant', (METRICS, REMOTE_WRITE)) >= 150
        assert split.pending_age('tenant', (LOGS,)) >= 170
        assert split.pending_age('other', (LOGS,)) == 0
        assert split.pending_age('tenant', (TRACES,)) == 0
        split.legacy.write('UPDATE receipts SET delivered_at=? WHERE id=?', (time.time(), ident))
        assert split.pending_age('tenant', (METRICS, REMOTE_WRITE)) == 0
        logs.indexes.remove('receipts_freshness')
        with pytest.raises(sqlite3.OperationalError, match='not ready'):
            split.pending_age('tenant', (LOGS,))
        assert split.pending_age('tenant', (METRICS, REMOTE_WRITE)) == 0


def test_activation_catalog_fails_closed_when_missing_or_mismatched(tmp_path):
    path = tmp_path / 'receipts.sqlite'
    directory = tmp_path / 'receipts.sqlite.signals'
    with open_journal(path, LIMITS, prepare=True) as split:
        split.append('tenant', TRACES, b'retain')
    for limits in (None, LIMITS.replace('"logs":12', '"logs":14')):
        with pytest.raises(ValueError), open_journal(path, limits):
            pytest.fail('changed profile was accepted')
    target = directory / 'traces.sqlite'
    target.rename(target.with_suffix('.retained'))
    with pytest.raises(ValueError, match='missing'), open_journal(path, LIMITS):
        pytest.fail('missing partition was silently created')
    assert not target.exists()
    with Journal(target):
        pass
    with pytest.raises(sqlite3.OperationalError, match='journal_partition'), open_journal(path, LIMITS):
        pytest.fail('a different SQLite file was accepted')
    target.with_suffix('.retained').replace(target)
    with open_journal(path, LIMITS, prepare=True) as split:
        _, ident = split.append('tenant', TRACES, b'retain')
        assert get_receipt(split.signals['traces'], ident)[0] == b'retain'
    marker = directory / 'catalog.json'
    catalog = json.loads(marker.read_bytes())
    catalog['identities']['metrics'], catalog['identities']['logs'] = (
        catalog['identities']['logs'], catalog['identities']['metrics'])
    marker.write_text(json.dumps(catalog))
    with pytest.raises(ValueError, match='witness'), open_journal(path, LIMITS):
        pytest.fail('tampered catalog was accepted')
    (tmp_path / 'receipts.sqlite.signals.active').write_bytes(module._catalog_digest(marker.read_bytes()))
    with pytest.raises(ValueError, match='identity'), open_journal(path, LIMITS):
        pytest.fail('swapped partition identities were accepted')


def test_missing_entire_signal_directory_neither_disables_nor_recreates_the_layout(tmp_path):
    path = tmp_path / 'receipts.sqlite'
    directory = tmp_path / 'receipts.sqlite.signals'
    anchor = tmp_path / 'receipts.sqlite.signals.active'
    with open_journal(path, LIMITS, prepare=True) as split:
        split.append('tenant', TRACES, b'retain')
    assert anchor.read_bytes() == module._catalog_digest((directory / 'catalog.json').read_bytes())
    directory.rename(tmp_path / 'manually-moved')
    for limits in (None, LIMITS):
        with pytest.raises(ValueError, match='must both be present'), open_journal(path, limits):
            pytest.fail('missing activated directory was accepted')
    assert not directory.exists()


def test_gateway_lifetime_shared_witness_lock_excludes_native_restore(tmp_path):
    path = tmp_path / 'receipts.sqlite'
    anchor = tmp_path / 'receipts.sqlite.signals.active'
    with open_journal(path, LIMITS, prepare=True) as split:
        split.append('tenant', TRACES, b'retain')
        with anchor.open('rb') as backup:
            fcntl.flock(backup.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        with anchor.open('rb') as restore, pytest.raises(BlockingIOError):
            fcntl.flock(restore.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    with anchor.open('rb') as restore:
        fcntl.flock(restore.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError), open_journal(path, LIMITS):
            pytest.fail('gateway accepted while native restore held the witness')
    with open_journal(path, LIMITS, prepare=True) as split:
        assert split.append('tenant', TRACES, b'retain')[0] is split.signals['traces']


def test_new_replay_indexes_are_scoped_without_reindexing_legacy(tmp_path):
    path = tmp_path / 'receipts.sqlite'
    with open_journal(path, LIMITS, prepare=True) as split:
        for store, expected in ((split.legacy, False), (split.signals['metrics'], True)):
            with store.connection() as db:
                delivery_plan = db.execute('EXPLAIN QUERY PLAN SELECT id FROM receipts '
                    'WHERE route=? AND due_at<=? AND rejected_at IS NULL AND delivered_at IS NULL ORDER BY due_at LIMIT 1',
                    (METRICS, time.time())).fetchone()[3]
                peer_plan = db.execute('EXPLAIN QUERY PLAN SELECT id FROM receipts '
                    'WHERE route=? AND replica_due_at<=? AND replica_due_at IS NOT NULL AND replicated_at IS NULL '
                    'ORDER BY replica_due_at LIMIT 1', (METRICS, time.time())).fetchone()[3]
            assert ('receipts_due (route=? AND due_at<?)' in delivery_plan) is expected
            assert ('receipts_replica_due (route=? AND replica_due_at>? AND replica_due_at<?)' in peer_plan) is expected


def test_logical_quota_full_metrics_does_not_starve_logs_or_traces(tmp_path):
    with open_journal(tmp_path / 'receipts.sqlite', LIMITS, prepare=True) as split:
        body = b'x' * (4 * module.MIB)
        owner, first = split.append('tenant', METRICS, body)
        with pytest.raises(ReceiptAdmissionError, match='journal full'):
            split.append('tenant', METRICS, b'y' + body[:-1])
        assert split.append('tenant', METRICS, body) == (owner, first)
        assert split.append('tenant', LOGS, body)[0] is split.signals['logs']
        assert split.append('tenant', TRACES, body)[0] is split.signals['traces']


@pytest.mark.parametrize('pressure', ['filesystem', 'WAL'])
def test_new_admission_reserve_does_not_block_known_receipts_or_acks(tmp_path, monkeypatch, pressure):
    with open_journal(tmp_path / 'receipts.sqlite', LIMITS, prepare=True) as split:
        owner, ident = split.append('tenant', METRICS, b'known', replicate=True)
        if pressure == 'filesystem':
            monkeypatch.setattr(module.os, 'statvfs', lambda path: SimpleNamespace(f_bavail=0, f_frsize=4096))
        else:
            monkeypatch.setattr(module, 'SIGNAL_WAL_LIMIT', 4096)
        stop = Event()
        writer = Thread(target=owner.run_writer, args=(stop,))
        writer.start()
        try:
            assert owner.writer_ready.wait(2)
            assert split.append('tenant', METRICS, b'known', replicate=True) == (owner, ident)
            with pytest.raises(ReceiptAdmissionError, match=pressure + ' reserve'):
                split.append('tenant', METRICS, b'refuse')
            split.replicated((owner, ident))
            owner.write('UPDATE receipts SET delivered_at=? WHERE id=?', (time.time(), ident))
            assert get_receipt(owner, ident)[2] and get_receipt(owner, ident)[4]
            owner.prune(time.time() + 1, stop=stop)
            assert get_receipt(owner, ident) is None
        finally:
            stop.set()
            writer.join(2)
            assert not writer.is_alive()


def test_pinned_signal_wal_is_preserved_and_space_recovers_after_reader(tmp_path, monkeypatch):
    class CheckpointOnce:
        called = False

        def wait(self, _):
            previous, self.called = self.called, True
            return previous

    with open_journal(tmp_path / 'receipts.sqlite', LIMITS, prepare=True) as split:
        metrics = split.signals['metrics']
        wal = metrics.path.with_name(metrics.path.name + '-wal')
        monkeypatch.setattr(module, 'SIGNAL_WAL_LIMIT', 768 * 1024)
        with metrics.connection() as reader:
            reader.execute('BEGIN')
            assert reader.execute('SELECT COUNT(*) FROM receipts').fetchone() == (0,)
            split.append('tenant', METRICS, b'x' * (416 * 1024))
            with pytest.raises(ReceiptAdmissionError, match='WAL reserve'):
                split.append('tenant', METRICS, b'y' * (416 * 1024))
            previous_size = wal.stat().st_size
            metrics.checkpoint(CheckpointOnce())
            assert wal.stat().st_size == previous_size
            assert reader.execute('SELECT COUNT(*) FROM receipts').fetchone() == (0,)
        metrics.checkpoint(CheckpointOnce())
        assert wal.stat().st_size == 0
        _, ident = split.append('tenant', METRICS, b'y' * (416 * 1024))
        assert get_receipt(metrics, ident)[0] == b'y' * (416 * 1024)


def test_interrupted_staging_publishes_no_partial_lanes(tmp_path, monkeypatch):
    path = tmp_path / 'receipts.sqlite'
    directory = tmp_path / 'receipts.sqlite.signals'
    with Journal(path) as old:
        ident = old.append('tenant', LOGS, b'old')
    with monkeypatch.context() as patch:
        sync_directory = module._sync_directory
        def fail_before_rename(value):
            if value.name == 'catalog':
                raise OSError('simulated activation crash')
            return sync_directory(value)
        patch.setattr(module, '_sync_directory', fail_before_rename)
        with pytest.raises(OSError, match='activation crash'), open_journal(path, LIMITS):
            pytest.fail('partial activation returned a journal')
    assert not directory.exists()
    with open_journal(path, LIMITS, prepare=True) as split:
        assert split.append('tenant', LOGS, b'old') == (split.legacy, ident)


def test_interrupted_publication_never_uses_an_orphan_catalog(tmp_path, monkeypatch):
    path = tmp_path / 'receipts.sqlite'
    directory = tmp_path / 'receipts.sqlite.signals'
    with Journal(path) as old:
        ident = old.append('tenant', LOGS, b'old', replicate=True)
        prior = get_receipt(old, ident)
    with monkeypatch.context() as patch:
        def fail_before_activating(*_):
            raise OSError('simulated activation witness interruption')
        patch.setattr(module.os, 'link', fail_before_activating)
        with pytest.raises(OSError, match='interruption'), open_journal(path, LIMITS):
            pytest.fail('unsealed publication returned a journal')
    assert (directory / 'catalog.json').is_file()
    assert not (tmp_path / 'receipts.sqlite.signals.active').exists()
    for limits in (None, LIMITS):
        with pytest.raises(ValueError, match='must both be present'), open_journal(path, limits):
            pytest.fail('orphan signal catalog was accepted')
    with Journal(path) as old:
        assert get_receipt(old, ident) == prior


def test_duplicate_writes_only_when_adding_a_new_peer_obligation(tmp_path):
    with open_journal(tmp_path / 'receipts.sqlite', LIMITS, prepare=True) as split:
        owner, ident = split.append('tenant', LOGS, b'first')
        wal = owner.path.with_name(owner.path.name + '-wal')
        earlier = wal.stat().st_size
        before = get_receipt(owner, ident)
        assert split.append('tenant', LOGS, b'first') == (owner, ident)
        assert wal.stat().st_size == earlier
        assert split.append('tenant', LOGS, b'first', replicate=True) == (owner, ident)
        assert wal.stat().st_size > earlier
        after = get_receipt(owner, ident)
        assert after[:3] == before[:3] and after[3] is not None
        earlier = wal.stat().st_size
        assert split.append('tenant', LOGS, b'first', replicate=True) == (owner, ident)
        assert wal.stat().st_size == earlier
        assert get_receipt(owner, ident) == after


def test_successful_replication_retries_local_ack_without_a_second_send(tmp_path, monkeypatch):
    with open_journal(tmp_path / 'receipts.sqlite', LIMITS, prepare=True) as split:
        owner, ident = split.append('tenant', LOGS, b'outbox', replicate=True)
        send_calls, transitions = [], []
        stop = Event()
        commit = owner._write_replay

        def send(tenant, route, packet):
            send_calls.append((tenant, route, packet))
            return True

        def transient(statement, params, event):
            transitions.append((statement, params))
            if len(transitions) == 1:
                raise sqlite3.OperationalError('database is locked')
            try:
                return commit(statement, params, event)
            finally:
                stop.set()

        monkeypatch.setattr(owner, '_write_replay', transient)
        owner.run_replication(send, stop, route=LOGS)
        assert send_calls == [('tenant', LOGS, b'outbox')]
        assert len(transitions) == 2 and transitions[0] == transitions[1]
        assert get_receipt(owner, ident)[4] is not None


def test_two_receipt_http_keeps_signature_and_exact_signal_ownership(tmp_path):
    key = bytes(32)
    project = 'synthetic-project'
    tenant = gateway.tenant_id(project)
    token = gateway.issue_token(key, project, int(time.time()) + 60)
    path = tmp_path / 'local.sqlite'
    with Journal(path) as old:
        legacy_id = old.append(tenant, LOGS, b'legacy')
    with (open_journal(path, LIMITS, prepare=True) as local,
          open_journal(tmp_path / 'peer.sqlite', LIMITS, prepare=True) as peer,
          gateway.GatewayServer(('127.0.0.1', 0), key, journal=peer, peer=('127.0.0.1', 1)) as secondary,
          gateway.GatewayServer(('127.0.0.1', 0), key, journal=local, peer=secondary.server_address) as primary):
        servers = [Thread(target=server.serve_forever) for server in (primary, secondary)]
        for server_thread in servers:
            server_thread.start()
        try:
            for route, data in [(LOGS, b'legacy'), (METRICS, b'timeseries')]:
                with closing(HTTPConnection(*primary.server_address, timeout=5)) as http:
                    http.request('POST', route, data, {'Authorization': f'Bearer {token}',
                        'Content-Type': 'application/x-protobuf'})
                    with http.getresponse() as response:
                        assert response.status == 200
            ident = module.receipt_id(tenant, METRICS, b'timeseries')
            assert get_receipt(local.legacy, legacy_id)[4] is not None
            assert get_receipt(local.signals['logs'], legacy_id) is None
            assert get_receipt(local.signals['metrics'], ident)[4] is not None
            assert get_receipt(peer.signals['logs'], legacy_id)[3:] == (None, None)
            assert get_receipt(peer.signals['metrics'], ident)[3:] == (None, None)
        finally:
            for server in (primary, secondary):
                server.shutdown()
            for server_thread in servers:
                server_thread.join(2)
                assert not server_thread.is_alive()
