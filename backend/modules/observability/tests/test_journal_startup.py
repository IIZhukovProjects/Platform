"""Small native SQLite/WAL regressions; safe to run on a bounded RAM filesystem."""

import hashlib
import http.client
from pathlib import Path
import sqlite3
import tempfile
from threading import Event, Thread
import unittest
from unittest.mock import patch

from platform_backend.modules.observability import otlp_journal as module
from platform_backend.modules.observability.otlp_journal import Journal, METADATA_HEADROOM, receipt_id
from platform_backend.modules.observability.otlp_gateway import GatewayServer
from agent.src.tasks.observability_journal import restore_journal, snapshot_journal


class JournalStartupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='journal-startup-')
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def legacy(self, path, *, nullable=False, cap=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path)
        db.execute('PRAGMA page_size=4096')
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA synchronous=FULL')
        if cap:
            db.execute(f'PRAGMA max_page_count={cap // 4096}')
        db.executescript('''CREATE TABLE receipts(id TEXT PRIMARY KEY,tenant TEXT NOT NULL,route TEXT NOT NULL,
            body BLOB NOT NULL,delivered_at REAL,due_at REAL NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,
            rejected_at REAL);
            CREATE INDEX receipts_due ON receipts(due_at) WHERE delivered_at IS NULL;
            CREATE INDEX receipts_delivered ON receipts(delivered_at) WHERE delivered_at IS NOT NULL;''')
        if nullable:
            for name, kind in [('accepted_at', 'REAL'), ('replica_due_at', 'REAL'),
                               ('replicated_at', 'REAL'), ('replica_attempts', 'INTEGER DEFAULT 0')]:
                db.execute('ALTER TABLE receipts ADD COLUMN ' + name + ' ' + kind)
        db.commit()
        return db

    def add(self, db, body):
        ident = receipt_id('tenant', '/v1/logs', body)
        with db:
            db.execute("INSERT INTO receipts(id,tenant,route,body,due_at) VALUES(?,'tenant','/v1/logs',?,1)", (ident, body))
        return ident

    def hashes(self, db):
        return {ident: hashlib.sha256(body).hexdigest() for ident, body in db.execute('SELECT id,body FROM receipts')}

    def test_near_cap_schema_and_indexes_do_not_rewrite_bodies_or_consume_headroom_for_new_payloads(self):
        path = self.root / 'receipts.sqlite'
        cap, serial = 8 * 1024**2, 0
        db = self.legacy(path, cap=cap)
        for size in (256 * 1024, 2048, 64):
            while True:
                body = serial.to_bytes(8, 'big') + b'x' * (size - 8)
                try:
                    self.add(db, body)
                    serial += 1
                except sqlite3.OperationalError as exc:
                    self.assertIn('full', str(exc))
                    break
        before = self.hashes(db)
        self.assertEqual(db.execute('PRAGMA page_count').fetchone()[0], cap // 4096)
        db.close()
        with Journal(path, size_limit=cap, keep_open=True, prepare=False) as journal:
            self.assertEqual(journal._keeper.total_changes, 0)
            self.assertFalse(journal.indexes_ready)
            self.assertTrue(journal.prepare_indexes())
            with journal.connection() as live:
                self.assertEqual(self.hashes(live), before)
                self.assertEqual(live.execute('PRAGMA synchronous').fetchone()[0], 2)
                self.assertEqual(live.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
                self.assertEqual(live.execute('PRAGMA max_page_count').fetchone()[0], (cap+METADATA_HEADROOM)//4096)
            wal = path.with_name(path.name+'-wal')
            self.assertLess(wal.stat().st_size, 1024**2)
            with self.assertRaisesRegex(sqlite3.OperationalError, 'full'):
                journal.append('tenant', '/v1/logs', b'new-payload')
            with journal.connection() as live:
                self.assertEqual(self.hashes(live), before)
            # Acknowledging a retained receipt still progresses at the payload cap.
            first = next(iter(before))
            journal.write('UPDATE receipts SET delivered_at=10 WHERE id=?', (first,))
            journal.prune(11)
            with journal.connection() as live:
                after = self.hashes(live)
            self.assertEqual(after, {k: v for k, v in before.items() if k != first})

    def test_legacy_age_is_durable_without_mass_update_for_both_old_schemas(self):
        for nullable in (False, True):
            with self.subTest(nullable=nullable):
                path = self.root / ('nullable.sqlite' if nullable else 'old.sqlite')
                db = self.legacy(path, nullable=nullable)
                ident = self.add(db, b'legacy')
                db.close()
                with patch.object(module.time, 'time', return_value=1000):
                    with Journal(path, keep_open=True) as journal:
                        self.assertEqual(journal._keeper.total_changes, 0)
                        self.assertEqual(journal.pending_age('tenant', ('/v1/logs',)), 0)
                        journal.write('UPDATE receipts SET due_at=2000, attempts=101 WHERE id=?', (ident,))
                with patch.object(module.time, 'time', return_value=1121):
                    with Journal(path) as journal:
                        self.assertEqual(journal.pending_age('tenant', ('/v1/logs',)), 121)
                        self.assertEqual(journal.pending_age('other', ('/v1/logs',)), 0)

    def test_deferred_index_budget_keeps_queue_and_health_alive_but_readiness_closed(self):
        path = self.root / 'deferred.sqlite'
        db = self.legacy(path)
        self.add(db, b'one')
        self.add(db, b'two')
        db.close()
        with patch.object(module, 'INDEX_ROW_LIMIT', 1), Journal(path, keep_open=True, prepare=False) as journal:
            self.assertFalse(journal.prepare_indexes())
            with self.assertRaises(sqlite3.OperationalError):
                journal.pending_age('tenant', ('/v1/logs',))
            stop = Event()
            writer = Thread(target=journal.run_writer, args=(stop,))
            writer.start()
            self.assertTrue(journal.writer_ready.wait(3))
            try:
                with GatewayServer(('127.0.0.1', 0), bytes(range(32)), journal=journal) as server:
                    thread = Thread(target=server.serve_forever)
                    thread.start()
                    try:
                        for path, status in [('/healthz', 204), ('/readyz', 503)]:
                            client = http.client.HTTPConnection(*server.server_address, timeout=3)
                            client.request('GET', path)
                            self.assertEqual(client.getresponse().status, status)
                            client.close()
                        with patch.object(module, 'INDEX_ROW_LIMIT', 50000):
                            self.assertTrue(journal.prepare_indexes())
                        client = http.client.HTTPConnection(*server.server_address, timeout=3)
                        client.request('GET', '/readyz')
                        self.assertEqual(client.getresponse().status, 204)
                        client.close()
                    finally:
                        server.shutdown()
                        thread.join(3)
            finally:
                stop.set()
                writer.join(3)

    def test_full_new_append_does_not_roll_back_other_writer_ack(self):
        path = self.root / 'batch.sqlite'
        journal = Journal(path, size_limit=128 * 1024)
        ident = journal.append('tenant', '/v1/logs', b'retained' * 4096)
        from platform_backend.modules.observability.otlp_journal import Write
        bad = Write('INSERT INTO receipts(id,tenant,route,body,due_at,accepted_at) VALUES(?,?,?,?,?,?)',
                    ('new', 'tenant', '/v1/logs', b'x' * 131072, 1, 1), new_receipt=True)
        ack = Write('UPDATE receipts SET delivered_at=10 WHERE id=?', (ident,))
        journal.writes.put(bad)
        journal.writes.put(ack)
        stop = Event()
        writer = Thread(target=journal.run_writer, args=(stop,))
        writer.start()
        try:
            self.assertTrue(bad.done.wait(3))
            self.assertTrue(ack.done.wait(3))
            self.assertIsNotNone(bad.error)
            self.assertIsNone(ack.error)
            with journal.connection() as db:
                self.assertEqual(db.execute('SELECT delivered_at FROM receipts WHERE id=?', (ident,)).fetchone()[0], 10)
        finally:
            stop.set()
            writer.join(3)

    def test_interrupted_index_build_keeps_schema_age_and_pending_receipts_committed(self):
        path = self.root / 'interrupted.sqlite'
        db = self.legacy(path, nullable=True)
        for i in range(200):
            self.add(db, i.to_bytes(4, 'big'))
        before = self.hashes(db)
        db.close()
        with patch.object(module.time, 'time', return_value=1000), Journal(path, keep_open=True, prepare=False) as journal:
            with patch.object(module, 'INDEX_WORK_LIMIT', 0):
                self.assertFalse(journal.prepare_indexes())
            self.assertFalse(journal.indexes_ready)
            with journal.connection() as live:
                self.assertEqual(self.hashes(live), before)
        with patch.object(module.time, 'time', return_value=1121), Journal(path) as journal:
            self.assertTrue(journal.indexes_ready)
            self.assertEqual(journal.pending_age('tenant', ('/v1/logs',)), 121)

    def test_aborted_index_preparation_is_not_retried_each_maintenance_tick(self):
        class Stop:
            ticks = 0
            def is_set(self):
                return self.ticks >= 3
            def wait(self, _):
                self.ticks += 1
        with Journal(self.root / 'retry.sqlite', keep_open=True, prepare=False) as journal:
            with patch.object(journal, 'prepare_indexes', return_value=False) as prepare, \
                    patch.object(journal.prepare_requested, 'set', wraps=journal.prepare_requested.set) as request, \
                    patch.object(journal, 'prune') as prune:
                with patch.object(module.time, 'monotonic', return_value=1000):
                    journal.maintenance(Stop())
            self.assertEqual(request.call_count, 1)
            self.assertTrue(journal.prepare_requested.is_set())
            self.assertEqual(prepare.call_count, 0)  # Only the writer may prepare.
            self.assertEqual(prune.call_count, 0)  # No competing maintenance DML.

    def test_legacy_delivery_index_can_drain_before_missing_indexes_are_prepared(self):
        path = self.root / 'legacy-drain.sqlite'
        db = self.legacy(path)
        self.add(db, b'one')
        self.add(db, b'two')
        with db:
            db.execute('UPDATE receipts SET delivered_at=1')
        db.close()
        with patch.object(module, 'INDEX_ROW_LIMIT', 1), Journal(path, keep_open=True, prepare=False) as journal:
            self.assertFalse(journal.prepare_indexes())
            self.assertNotIn('receipts_rejected', journal.indexes)
            journal.prune(2)
            with journal.connection() as live:
                self.assertEqual(live.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 0)
            self.assertTrue(journal.prepare_indexes())
            self.assertTrue(journal.indexes_ready)

    def test_deferred_outbox_index_cannot_lose_or_prune_peer_obligation(self):
        with Journal(self.root / 'outbox.sqlite', keep_open=True, prepare=False) as journal:
            ident = journal.append('tenant', '/v1/logs', b'pending-peer', replicate=True)
            journal.write('UPDATE receipts SET delivered_at=10 WHERE id=?', (ident,))
            self.assertTrue(journal.prepare_indexes())
            journal.prune(11)
            with journal.connection() as db:
                self.assertEqual(db.execute('SELECT id FROM receipts').fetchall(), [(ident,)])
            stop, called = Event(), Event()
            def send(*args):
                called.set()
                stop.set()
                return True
            worker = Thread(target=journal.run_replication, args=(send, stop))
            worker.start()
            worker.join(3)
            self.assertTrue(called.is_set())
            self.assertFalse(worker.is_alive())
            journal.prune(11)
            with journal.connection() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 0)

    def test_expired_rejected_legacy_backlog_drains_without_its_cleanup_index(self):
        path = self.root / 'rejected-drain.sqlite'
        db = self.legacy(path)
        self.add(db, b'rejected-one')
        self.add(db, b'rejected-two')
        with db:
            db.execute('UPDATE receipts SET rejected_at=1')
        db.close()
        with patch.object(module, 'INDEX_ROW_LIMIT', 1), Journal(path, keep_open=True, prepare=False) as journal:
            self.assertFalse(journal.prepare_indexes())
            self.assertNotIn('receipts_rejected', journal.indexes)
            journal.prune(2)
            with journal.connection() as live:
                self.assertEqual(live.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 0)
            self.assertTrue(journal.prepare_indexes())
            self.assertTrue(journal.indexes_ready)

    def test_legacy_fallback_does_not_require_either_cleanup_index(self):
        for rejected_index in (False, True):
            with self.subTest(rejected_index=rejected_index):
                path = self.root / ('delivered-missing.sqlite' if rejected_index else 'both-missing.sqlite')
                db = self.legacy(path)
                self.add(db, b'delivered-one')
                self.add(db, b'delivered-two')
                with db:
                    db.execute('UPDATE receipts SET delivered_at=1')
                    db.execute('DROP INDEX receipts_delivered')
                    if rejected_index:
                        db.execute('CREATE INDEX receipts_rejected ON receipts(rejected_at) WHERE rejected_at IS NOT NULL')
                db.close()
                with patch.object(module, 'INDEX_ROW_LIMIT', 1), Journal(path, keep_open=True, prepare=False) as journal:
                    self.assertFalse(journal.prepare_indexes())
                    self.assertNotIn('receipts_delivered', journal.indexes)
                    journal.prune(2)
                    with journal.connection() as live:
                        self.assertEqual(live.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 0)
                    self.assertTrue(journal.prepare_indexes())

    def test_legacy_fallback_retains_pending_fresh_and_peer_obligated_receipts(self):
        path = self.root / 'prune-obligations.sqlite'
        db = self.legacy(path, nullable=True)
        ids = {name: self.add(db, name.encode()) for name in (
            'pending', 'peer-pending', 'fresh', 'peer-acked-pending-local',
            'expired-rejected', 'expired-delivered', 'expired-rejected-peer-acked')}
        with db:
            db.execute('UPDATE receipts SET delivered_at=1,replica_due_at=1 WHERE id=?', (ids['peer-pending'],))
            db.execute('UPDATE receipts SET rejected_at=100 WHERE id=?', (ids['fresh'],))
            db.execute('UPDATE receipts SET replica_due_at=1,replicated_at=2 WHERE id=?', (ids['peer-acked-pending-local'],))
            db.execute('UPDATE receipts SET rejected_at=1 WHERE id=?', (ids['expired-rejected'],))
            db.execute('UPDATE receipts SET delivered_at=1 WHERE id=?', (ids['expired-delivered'],))
            db.execute('UPDATE receipts SET rejected_at=1,replica_due_at=1,replicated_at=2 WHERE id=?',
                       (ids['expired-rejected-peer-acked'],))
        db.close()
        with Journal(path, keep_open=True, prepare=False) as journal:
            self.assertNotIn('receipts_rejected', journal.indexes)
            journal.prune(10)
            with journal.connection() as live:
                retained = {row[0] for row in live.execute('SELECT id FROM receipts')}
            self.assertEqual(retained, {ids[name] for name in (
                'pending', 'peer-pending', 'fresh', 'peer-acked-pending-local')})

    def test_legacy_fallback_scans_bounded_pk_pages_and_wraps_lower_inserts(self):
        path = self.root / 'prune-pages.sqlite'
        db = self.legacy(path)
        with db:
            db.executemany("INSERT INTO receipts(id,tenant,route,body,due_at,rejected_at) VALUES(?,'tenant','/v1/logs',X'00',1,?)",
                           [(f'{i:04d}', None if i < 1512 else 1) for i in range(1000, 1513)])
        db.close()
        with Journal(path, keep_open=True, prepare=False) as journal:
            # The first full page contains no eligible rows. It must still
            # advance exactly 512 primary-key entries without reading bodies.
            journal.prune(10)
            self.assertEqual(journal._prune_after, '1511')
            with journal.connection() as live:
                self.assertEqual(live.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 513)
                live.execute("INSERT INTO receipts(id,tenant,route,body,due_at,rejected_at) VALUES('0001','tenant','/v1/logs',X'01',1,1)")
                plan = live.execute('EXPLAIN QUERY PLAN SELECT id FROM receipts WHERE id>? ORDER BY id LIMIT 512', ('1511',)).fetchall()
            self.assertTrue(any('COVERING INDEX' in row[3] for row in plan))
            self.assertFalse(any('TEMP B-TREE' in row[3] for row in plan))
            journal.prune(10)
            self.assertIsNone(journal._prune_after)
            with journal.connection() as live:
                self.assertEqual(live.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 513)
                self.assertIsNotNone(live.execute("SELECT id FROM receipts WHERE id='0001'").fetchone())
                self.assertIsNone(live.execute("SELECT id FROM receipts WHERE id='1512'").fetchone())
            journal.prune(10)
            self.assertEqual(journal._prune_after, '1510')
            with journal.connection() as live:
                self.assertEqual(live.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 512)
                self.assertIsNone(live.execute("SELECT id FROM receipts WHERE id='0001'").fetchone())

    def test_legacy_fallback_rechecks_peer_obligation_before_delete(self):
        from contextlib import contextmanager
        path = self.root / 'prune-concurrent-peer.sqlite'
        db = self.legacy(path, nullable=True)
        ident = self.add(db, b'new-peer-obligation')
        with db:
            db.execute('UPDATE receipts SET rejected_at=1 WHERE id=?', (ident,))
        db.close()
        with Journal(path, keep_open=True, prepare=False) as journal:
            original = journal.connection
            observed = []
            @contextmanager
            def interleaved_connection():
                with original() as live:
                    class Proxy:
                        def execute(inner, statement, params=()):
                            observed.append(statement)
                            if statement.startswith('DELETE FROM receipts WHERE id IN'):
                                self.assertFalse(live.in_transaction)
                                with sqlite3.connect(path) as concurrent:
                                    concurrent.execute('UPDATE receipts SET replica_due_at=1 WHERE id=?', (ident,))
                            return live.execute(statement, params)
                    yield Proxy()
            with patch.object(journal, 'connection', interleaved_connection):
                journal.prune(10)
            self.assertTrue(any(q.startswith('SELECT id FROM receipts') for q in observed))
            self.assertTrue(all('body' not in q.lower() for q in observed))
            with journal.connection() as live:
                self.assertEqual(live.execute('SELECT id,replica_due_at,replicated_at FROM receipts').fetchall(), [(ident, 1, None)])

    def test_legacy_fallback_commit_failure_keeps_cursor_and_rows(self):
        path = self.root / 'prune-failed-commit.sqlite'
        db = self.legacy(path)
        with db:
            db.executemany("INSERT INTO receipts(id,tenant,route,body,due_at,rejected_at) VALUES(?,'tenant','/v1/logs',X'00',1,1)",
                           [(f'{i:04d}',) for i in range(513)])
        db.close()
        with Journal(path, keep_open=True, prepare=False) as journal:
            original_connect = journal._connect
            def rejected_commit():
                live = original_connect()
                def authorize(action, first, *_):
                    return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_TRANSACTION and first == 'COMMIT' else sqlite3.SQLITE_OK
                live.set_authorizer(authorize)
                return live
            with patch.object(journal, '_connect', rejected_commit):
                with self.assertRaises(sqlite3.DatabaseError):
                    journal.prune(10)
            self.assertIsNone(journal._prune_after)
            with journal.connection() as live:
                self.assertEqual(live.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 513)
            journal.prune(10)
            self.assertEqual(journal._prune_after, '0511')
            with journal.connection() as live:
                self.assertEqual(live.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 1)
            journal.prune(10)
            self.assertIsNone(journal._prune_after)
            with journal.connection() as live:
                self.assertEqual(live.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 0)

    def test_42680_metadata_rows_complete_with_bounded_slow_storage_budget(self):
        class Clock:
            value = 0
            def monotonic(self):
                self.value += .005
                return self.value
        path = self.root / 'metadata-42680.sqlite'
        db = self.legacy(path, nullable=True)
        with db:
            db.executemany("""INSERT INTO receipts(id,tenant,route,body,due_at,accepted_at,
                delivered_at,rejected_at,replica_due_at,replicated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", [
                    (f'{i:064x}', 't' * 39 + str(i % 4), '/v1/logs' if i % 2 else '/v1/traces',
                     b'synthetic-metadata', 1, None if i % 3 else 3,
                     1 if i % 4 == 0 else None, 2 if i % 4 == 1 else None,
                     1 if i % 4 == 2 else None, None)
                    for i in range(42680)])
        db.close()
        with Journal(path, keep_open=True, prepare=False) as journal:
            with patch.object(module, 'INDEX_SECONDS', 1.0), patch.object(module.time, 'monotonic', Clock().monotonic):
                self.assertFalse(journal.prepare_indexes())
            self.assertFalse(journal.indexes_ready)
            with journal.connection() as live:
                self.assertEqual(live.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 42680)
            clock = Clock()
            with journal.connection() as preparation:
                with patch.object(module.time, 'monotonic', clock.monotonic):
                    self.assertTrue(journal.prepare_indexes(preparation))
                # This setting belongs to the preparation connection, not the
                # independent keeper or every future receipt connection.
                self.assertEqual(preparation.execute('PRAGMA temp_store').fetchone()[0], 2)
            self.assertLess(clock.value, module.INDEX_SECONDS)
            self.assertTrue(journal.indexes_ready)
            with journal.connection() as live:
                self.assertEqual(live.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 42680)
                self.assertEqual(live.execute('PRAGMA synchronous').fetchone()[0], 2)
                self.assertEqual(live.execute('PRAGMA journal_mode').fetchone()[0], 'wal')

    def test_preparation_time_budget_is_shared_across_missing_indexes(self):
        class Clock:
            value = 0
            def monotonic(self):
                return self.value
            def trace(self, statement):
                if statement.startswith('CREATE INDEX IF NOT EXISTS '):
                    self.value += .6
        with Journal(self.root / 'shared-budget.sqlite', keep_open=True, prepare=False) as journal:
            journal.append('tenant', '/v1/logs', b'pending')
            clock = Clock()
            with journal.connection() as live:
                live.set_trace_callback(clock.trace)
                with patch.object(module, 'INDEX_SECONDS', 1.0), patch.object(module.time, 'monotonic', clock.monotonic):
                    self.assertFalse(journal.prepare_indexes(live))
                committed = set(module.INDEXES) & journal.indexes
                self.assertGreater(len(committed), 0)
                self.assertLess(len(committed), len(module.INDEXES))
                # The interrupted preparation clears its progress callback,
                # leaving the durable queue available to the writer/replay.
                self.assertEqual(live.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 1)
            self.assertFalse(journal.indexes_ready)
            self.assertTrue(journal.prepare_indexes())

    def test_preparation_refreshes_index_catalog_after_another_preparer(self):
        with Journal(self.root / 'catalog-refresh.sqlite', keep_open=True, prepare=False) as journal:
            journal.append('tenant', '/v1/logs', b'pending')
            self.assertFalse(journal.indexes_ready)
            with journal.connection() as live:
                for name, definition in module.INDEXES.items():
                    live.execute('CREATE INDEX IF NOT EXISTS ' + name + ' ' + definition)
            self.assertFalse(journal.indexes_ready)
            # With all indexes already committed, row-budget deferral should
            # not hide readiness because of stale process-local metadata.
            with patch.object(module, 'INDEX_ROW_LIMIT', 0):
                self.assertTrue(journal.prepare_indexes())
            self.assertTrue(journal.indexes_ready)
            with journal.connection() as live:
                live.execute('DROP INDEX receipts_freshness')
            self.assertTrue(journal.indexes_ready)
            self.assertTrue(journal.prepare_indexes())
            with journal.connection() as live:
                names = {row[0] for row in live.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
            self.assertIn('receipts_freshness', names)
            self.assertTrue(journal.indexes_ready)

    def test_writer_prepares_fairly_under_continuous_queue_and_then_resumes(self):
        from platform_backend.modules.observability.otlp_journal import Write
        path = self.root / 'live-writer-prepare.sqlite'
        with Journal(path, keep_open=True, prepare=False) as journal:
            stop, release, preparing, producer_done = Event(), Event(), Event(), Event()
            items, producer_errors, preparation_observations = [], [], []
            def item(number):
                body = f'continuous-{number}'.encode()
                return Write("INSERT INTO receipts(id,tenant,route,body,due_at,accepted_at) VALUES(?,?,?,?,?,?)",
                             (receipt_id('tenant', '/v1/logs', body), 'tenant', '/v1/logs', body, 1, 1), new_receipt=True)
            for number in range(48):
                pending = item(number)
                items.append(pending)
                journal.writes.put_nowait(pending)
            self.assertTrue(journal.writes.full())
            def produce():
                try:
                    for number in range(48, 448):
                        pending = item(number)
                        journal.writes.put(pending, timeout=8)
                        items.append(pending)
                except Exception as error:
                    producer_errors.append(error)
                finally:
                    producer_done.set()
            original_prepare = journal.prepare_indexes
            def prepare(live):
                self.assertFalse(live.in_transaction)
                self.assertTrue(journal.prepare_requested.is_set())
                self.assertGreater(journal.writes.qsize(), 0)
                acknowledged = [pending for pending in items if pending.done.is_set()]
                self.assertGreater(len(acknowledged), 0)
                with sqlite3.connect(path) as reader:
                    committed = {row[0] for row in reader.execute('SELECT id FROM receipts')}
                self.assertTrue({pending.params[0] for pending in acknowledged} <= committed)
                preparation_observations.append(len(acknowledged))
                preparing.set()
                self.assertTrue(release.wait(5))
                result = original_prepare(live)
                self.assertTrue(journal.prepare_requested.is_set())
                return result
            producer = Thread(target=produce)
            writer = Thread(target=journal.run_writer, args=(stop,))
            maintenance = Thread(target=journal.maintenance, args=(stop,))
            with patch.object(journal, 'prepare_indexes', side_effect=prepare):
                producer.start()
                writer.start()
                self.assertTrue(journal.writer_ready.wait(3))
                try:
                    self.assertTrue(items[0].done.wait(3))
                    # A separate event is admitted even while the bounded write
                    # queue is continuously occupied; it cannot starve at tail.
                    journal.prepare_requested.set()
                    self.assertTrue(preparing.wait(3))
                    self.assertTrue(journal.prepare_requested.is_set())
                    with patch.object(journal, 'prune', wraps=journal.prune) as prune:
                        maintenance.start()
                        with GatewayServer(('127.0.0.1', 0), bytes(range(32)), journal=journal) as server:
                            http_thread = Thread(target=server.serve_forever)
                            http_thread.start()
                            try:
                                for route, status in (('/healthz', 204), ('/readyz', 503)):
                                    client = http.client.HTTPConnection(*server.server_address, timeout=3)
                                    client.request('GET', route)
                                    self.assertEqual(client.getresponse().status, status)
                                    client.close()
                                self.assertEqual(prune.call_count, 0)
                            finally:
                                server.shutdown()
                                http_thread.join(3)
                        release.set()
                        self.assertTrue(producer_done.wait(10))
                        producer.join(3)
                        self.assertFalse(producer.is_alive())
                        self.assertEqual(producer_errors, [])
                        self.assertEqual(len(items), 448)
                        for pending in items:
                            self.assertTrue(pending.done.wait(5))
                            self.assertIsNone(pending.error)
                        self.assertTrue(journal.indexes_ready)
                        self.assertFalse(journal.prepare_requested.is_set())
                        self.assertGreater(len(items), preparation_observations[0])
                finally:
                    release.set()
                    stop.set()
                    producer.join(10)
                    writer.join(5)
                    if maintenance.ident is not None:
                        maintenance.join(5)
            self.assertFalse(writer.is_alive())
            self.assertFalse(maintenance.is_alive())
            with journal.connection() as live:
                rows = dict(live.execute('SELECT id,body FROM receipts'))
            self.assertEqual(rows, {pending.params[0]: pending.params[3] for pending in items})

    def test_stopped_writer_does_not_start_pending_preparation(self):
        with Journal(self.root / 'stopped-prepare.sqlite', keep_open=True, prepare=False) as journal:
            journal.prepare_requested.set()
            stop = Event()
            stop.set()
            with patch.object(journal, 'prepare_indexes') as prepare:
                writer = Thread(target=journal.run_writer, args=(stop,))
                writer.start()
                writer.join(3)
            self.assertFalse(writer.is_alive())
            self.assertEqual(prepare.call_count, 0)
            self.assertFalse(journal.writer_ready.is_set())

    def test_direct_preparation_never_commits_an_open_receipt_transaction(self):
        path = self.root / 'open-transaction.sqlite'
        with Journal(path, keep_open=True, prepare=False) as journal:
            with journal.connection() as live:
                live.execute("INSERT INTO receipts(id,tenant,route,body,due_at) VALUES('uncommitted','tenant','/v1/logs',X'00',1)")
                self.assertTrue(live.in_transaction)
                self.assertFalse(journal.prepare_indexes(live))
                self.assertTrue(live.in_transaction)
                live.rollback()
            with journal.connection() as live:
                self.assertEqual(live.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 0)
                names = {row[0] for row in live.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
            self.assertFalse(set(module.INDEXES) <= names)

    def test_backup_restore_preserves_virtual_age_and_rejects_old_target_before_dml(self):
        source, target = self.root / 'source', self.root / 'target'
        old_target = self.root / 'old-target'
        path = source / 'volume-otlp-journal/receipts.sqlite'
        db = self.legacy(path, nullable=True)
        self.add(db, b'legacy')
        db.close()
        with patch.object(module.time, 'time', return_value=1000):
            Journal(path)
        destination = target / 'volume-otlp-journal/receipts.sqlite'
        destination.parent.mkdir(parents=True)
        with patch.object(module.time, 'time', return_value=2000):
            Journal(destination)
        archive = self.root / 'archive.tar.gz'
        snapshot_journal(source, archive)
        self.assertEqual(restore_journal(target, archive), {'receiptsAdded': 1})
        with patch.object(module.time, 'time', return_value=2121):
            self.assertEqual(Journal(destination).pending_age('tenant', ('/v1/logs',)), 1121)
        legacy = self.legacy(old_target / 'volume-otlp-journal/receipts.sqlite', nullable=True)
        legacy.close()
        with self.assertRaisesRegex(ValueError, 'virtual acceptance'):
            restore_journal(old_target, archive)
        with sqlite3.connect(old_target / 'volume-otlp-journal/receipts.sqlite') as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 0)

    def test_restore_keeps_earlier_live_virtual_age_when_adding_peer_obligation(self):
        source, target = self.root / 'source', self.root / 'target'
        paths = [root / 'volume-otlp-journal/receipts.sqlite' for root in (source, target)]
        for path, origin in zip(paths, (1000, 500)):
            db = self.legacy(path, nullable=True)
            self.add(db, b'same')
            db.close()
            with patch.object(module.time, 'time', return_value=origin):
                Journal(path)
        with sqlite3.connect(paths[0]) as db:
            db.execute('UPDATE receipts SET replica_due_at=1000')
        archive = self.root / 'age.tar.gz'
        snapshot_journal(source, archive)
        self.assertEqual(restore_journal(target, archive), {'receiptsAdded': 0})
        with sqlite3.connect(paths[1]) as db:
            row = db.execute('SELECT accepted_at,replica_due_at,replicated_at FROM receipts').fetchone()
        self.assertEqual(row, (500, 1000, None))


if __name__ == '__main__':
    unittest.main()
