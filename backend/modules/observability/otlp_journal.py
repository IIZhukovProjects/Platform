"""Durable local receipt and replay queue for the OTLP gateway."""

import fcntl
import hashlib
import json
import logging
import math
import os
import sqlite3
import tempfile
import time
import uuid
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock

RETENTION = 24 * 60 * 60
PRESSURE_RETENTION = 5 * 60
RECENT_SECONDS = 60
RECENT_BURST = 4
REPLAY_REPORT_SECONDS = 60
REPLAY_LOG = logging.getLogger('platform.otlp.replay')
PERMANENT_FAILURES = {400, 413, 415, 422}
METADATA_HEADROOM = 8 * 1024**2
MIB = 1024**2
LEGACY_LIMIT = 2048 * MIB
SIGNAL_LIMITS_ENV = 'OTLP_JOURNAL_SIGNAL_LIMITS'
SIGNAL_CATALOG = 'catalog.json'
SIGNAL_ROUTES = {
    'metrics': ('/v1/metrics', '/prometheus/write'),
    'logs': ('/v1/logs', '/loki/write'),
    'traces': ('/v1/traces',),
}
ROUTE_SIGNAL = {route: signal for signal, routes in SIGNAL_ROUTES.items() for route in routes}
SIGNAL_WAL_LIMIT = 128 * MIB
SIGNAL_DISK_RESERVE = 512 * MIB
INDEX_ROW_LIMIT = 50_000
INDEX_WORK_LIMIT = 8_000_000
INDEX_SECONDS = 30.0
INDEX_RETRY_SECONDS = 60
PRUNE_SCAN_ROWS = 256
PRUNE_WRITE_ROWS = 32
PRUNE_WRITE_BYTES = 4 * 1024**2
WRITE_BATCHES_BEFORE_PRUNE = 8
PRUNE_ELIGIBLE = ('(delivered_at < ? OR rejected_at < ?) '
                  'AND (replica_due_at IS NULL OR replicated_at IS NOT NULL)')
REPLICA_ACK = 'UPDATE receipts SET replicated_at=? WHERE id=? AND replicated_at IS NULL'
INDEXES = {
    'receipts_due': 'ON receipts(due_at) WHERE delivered_at IS NULL',
    'receipts_delivered': 'ON receipts(delivered_at) WHERE delivered_at IS NOT NULL',
    'receipts_replica_due': 'ON receipts(replica_due_at) WHERE replica_due_at IS NOT NULL AND replicated_at IS NULL',
    'receipts_rejected': 'ON receipts(rejected_at) WHERE rejected_at IS NOT NULL',
    'receipts_freshness': 'ON receipts(tenant,route,accepted_at) WHERE delivered_at IS NULL AND rejected_at IS NULL',
}
SIGNAL_INDEXES = {
    **INDEXES,
    'receipts_due': 'ON receipts(route,due_at) WHERE delivered_at IS NULL AND rejected_at IS NULL',
    'receipts_replica_due': ('ON receipts(route,replica_due_at) WHERE replica_due_at IS NOT NULL '
                             'AND replicated_at IS NULL'),
}


@dataclass(slots=True)
class ReplayHTTP:
    raw_status: int | None = None
    normalization: str | None = None


@dataclass
class Write:
    statement: str
    params: tuple
    done: Event = field(default_factory=Event)
    error: sqlite3.Error | None = None
    new_receipt: bool = False
    affected: int = 0


class ReceiptAdmissionError(sqlite3.OperationalError):
    """One new receipt was refused without invalidating the writer batch."""


def receipt_id(tenant, route, data):
    digest = hashlib.sha256(f"{tenant}\n{route}\n".encode())
    digest.update(data)
    return digest.hexdigest()


class Journal:
    def __init__(self, path, *, size_limit=LEGACY_LIMIT, keep_open=False, prepare=True,
                 require_existing=False, partition=None, initialize_partition=False):
        self.path = path
        self._uri = Path(path).absolute().as_uri() if require_existing or (partition and not initialize_partition) else None
        self._partition = partition
        self._index_specs = SIGNAL_INDEXES if partition is not None else INDEXES
        self.max_pages = size_limit // 4096
        self.wakeup = Event()
        self.writes = Queue(maxsize=48)
        self._prunes = Queue(maxsize=1)
        self._writer_started = Event()
        self._writer_start_lock = Lock()
        self.writer_ready = Event()
        self.prepare_requested = Event()
        self._keeper = None
        self.indexes = set()
        self._prune_after = None
        self._prune_after_completion = {}
        db = self._connect()
        try:
            if (partition is not None and not initialize_partition
                    and db.execute('SELECT id FROM journal_partition LIMIT 2').fetchall() != [(partition,)]):
                raise ValueError('Signal journal identity does not match its catalog')
            db.execute("PRAGMA page_size=4096")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS receipts (
                    id TEXT PRIMARY KEY,
                    tenant TEXT NOT NULL,
                    route TEXT NOT NULL,
                    body BLOB NOT NULL,
                    delivered_at REAL,
                    due_at REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0
                )
            """)
            columns = {
                column[1]: column for column in db.execute("PRAGMA table_info(receipts)")
            }
            origin = (float(columns['legacy_observed_at'][4]) if 'legacy_observed_at' in columns
                      else time.time())
            if not math.isfinite(origin) or origin < 0:
                raise ValueError('Invalid legacy journal acceptance origin')
            self.legacy_origin = origin
            # Constant ADD COLUMN defaults are virtual for pre-existing rows:
            # persist first-observed age in schema without rewriting body BLOBs.
            if 'legacy_observed_at' not in columns:
                db.execute(f'ALTER TABLE receipts ADD COLUMN legacy_observed_at REAL DEFAULT {origin!r}')
            if "rejected_at" not in columns:
                db.execute("ALTER TABLE receipts ADD COLUMN rejected_at REAL")
            for name, kind in (("accepted_at", f"REAL DEFAULT {origin!r}"), ("replica_due_at", "REAL"),
                               ("replicated_at", "REAL"), ("replica_attempts", "INTEGER NOT NULL DEFAULT 0")):
                if name not in columns:
                    db.execute(f"ALTER TABLE receipts ADD COLUMN {name} {kind}")
            if initialize_partition:
                db.execute('CREATE TABLE journal_partition (id TEXT NOT NULL PRIMARY KEY)')
                db.execute('INSERT INTO journal_partition VALUES (?)', (partition,))
            db.commit()
            self.indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
            if prepare:
                self.prepare_indexes(db)
            if keep_open:
                self._keeper = db
        finally:
            if self._keeper is None:
                db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self._keeper is not None:
            self._keeper.close()
            self._keeper = None

    @property
    def indexes_ready(self):
        return set(INDEXES) <= self.indexes

    @property
    def ready(self):
        return self.indexes_ready and self.writer_ready.is_set()

    def prepare_indexes(self, db=None):
        if db is None:
            with self.connection() as connection:
                return self.prepare_indexes(connection)
        if db.in_transaction:
            return False  # Never commit or index inside another receipt batch.
        # One budget covers the whole attempt, including metadata/count reads
        # and every missing index. Slow storage must not restart a fresh budget
        # for each index, nor must the original one-second limit prevent a
        # modest retained queue from ever becoming query-ready.
        started, work = time.monotonic(), 0
        def exhausted():
            return work > INDEX_WORK_LIMIT or time.monotonic() - started > INDEX_SECONDS
        def budget():
            nonlocal work
            work += 1000
            return exhausted()
        try:
            db.set_progress_handler(budget, 1000)
            # Another bounded preparation (or a restored journal) may already
            # have committed indexes. Do not retain a stale process-local view.
            self.indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
            if self.indexes_ready:
                return True
            # Count through the primary-key covering index, never load bodies.
            count = db.execute('SELECT COUNT(*) FROM (SELECT id FROM receipts LIMIT ?)',
                               (INDEX_ROW_LIMIT + 1,)).fetchone()[0]
            if count > INDEX_ROW_LIMIT:
                return False
            # The gateway root filesystem is read-only. Only bounded metadata
            # is sorted here (known fixed-size receipt identities/tenant/routes),
            # so SQLite must not spill its index sorter into /tmp. No bodies
            # participate in these indexes or the primary-key count above.
            db.execute("PRAGMA temp_store=MEMORY")
            for name, definition in self._index_specs.items():
                if name in self.indexes:
                    continue
                if exhausted():
                    return False
                with db:
                    db.execute('CREATE INDEX IF NOT EXISTS ' + name + ' ' + definition)
                self.indexes.add(name)
            return True
        except sqlite3.Error:
            return False  # Retain receipts; readiness stays closed until retry.
        finally:
            db.set_progress_handler(None, 0)

    def _connect(self):
        db = (sqlite3.connect(self._uri + '?mode=rw', timeout=3, uri=True) if self._uri
              else sqlite3.connect(self.path, timeout=3))
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute(f"PRAGMA max_page_count={self.max_pages + METADATA_HEADROOM // 4096:d}")
            return db
        except BaseException:
            db.close()
            raise

    @contextmanager
    def connection(self):
        db = self._connect()
        try:
            with db:
                yield db
        finally:
            db.close()

    def append(self, tenant, route, data, *, replicate=False):
        ident = receipt_id(tenant, route, data)
        self._append(ident, tenant, route, data, replicate=replicate)
        return ident

    def _append(self, ident, tenant, route, data, *, replicate):
        now = time.time()
        self.write(
            """INSERT INTO receipts(id, tenant, route, body, due_at, accepted_at, replica_due_at)
               VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET
               replica_due_at=excluded.replica_due_at
               WHERE receipts.replica_due_at IS NULL AND excluded.replica_due_at IS NOT NULL""",
            (ident, tenant, route, data, now, now, now if replicate else None),
            new_receipt=True,
        )
        self.wakeup.set()

    def retain_existing(self, ident, *, replicate):
        # WAL readers do not take the legacy writer's transaction lock. Never
        # send a new identity through the old writer or carry its BLOB here.
        uri = Path(self.path).absolute().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, timeout=0.1, uri=True)) as db:
            row = db.execute('SELECT replica_due_at,replicated_at FROM receipts WHERE id=?', (ident,)).fetchone()
        if row is None:
            return False
        if not replicate or any(stamp is not None for stamp in row):
            return True
        # A first peer obligation needs a durable update. Concurrent retention
        # can remove a completed row; never recreate that row in the old DB.
        return bool(self.write('UPDATE receipts SET replica_due_at=COALESCE(replica_due_at,?) WHERE id=?',
                               (time.time(), ident)))

    def replicated(self, ident):
        self.write(REPLICA_ACK, (time.time(), ident))

    def run_replication(self, send, stop, *, route=None):
        """Independent persistent outbox; local backend delivery cannot starve it.

        The peer's authenticated receipt proves durable append, not successful
        backend ingestion. Pending peer copies never expire under pressure.
        """
        while not stop.is_set():
            if 'receipts_replica_due' not in self.indexes:
                stop.wait(1)
                continue
            try:
                with self.connection() as db:
                    query = """SELECT id,tenant,route,body,replica_attempts FROM receipts
                        WHERE replica_due_at IS NOT NULL AND replicated_at IS NULL
                          AND replica_due_at<=?"""
                    params = (time.time(),)
                    if route:
                        query += " AND route=?"
                        params += (route,)
                    entry = db.execute(query + " ORDER BY replica_due_at LIMIT 1", params).fetchone()
                if entry is None:
                    stop.wait(.5)
                    continue
                ident, tenant, entry_route, body, attempts = entry
                if send(tenant, entry_route, body):
                    del entry, body
                    params = (time.time(), ident)
                    while True:
                        try:
                            if not self._write_replay(REPLICA_ACK, params, stop):
                                return
                            break
                        except sqlite3.Error:
                            # The peer has already durably accepted the packet.
                            # Retry only the local ACK while this worker lives.
                            if stop.wait(1):
                                return
                else:
                    self.write("UPDATE receipts SET replica_attempts=?,replica_due_at=? WHERE id=?",
                        (attempts+1, time.time()+min(60, 2**min(attempts,6)), ident))
            except (sqlite3.Error, OSError):
                stop.wait(1)

    def pending_age(self, tenant, routes):
        """Positive stale evidence, never infer failure from an empty query."""
        if 'receipts_freshness' not in self.indexes:
            raise sqlite3.OperationalError('Receipt freshness index is not ready')
        stamps = []
        with self.connection() as db:
            for route in routes:
                where = (' FROM receipts INDEXED BY receipts_freshness WHERE tenant=? AND route=? '
                         'AND delivered_at IS NULL AND rejected_at IS NULL ')
                stamp = db.execute('SELECT MIN(accepted_at)' + where + 'AND accepted_at IS NOT NULL',
                                   (tenant, route)).fetchone()[0]
                if stamp is not None:
                    stamps.append(stamp)
                if db.execute('SELECT 1' + where + 'AND accepted_at IS NULL LIMIT 1', (tenant, route)).fetchone():
                    stamps.append(self.legacy_origin)
        return max(0, time.time()-min(stamps)) if stamps else 0

    def _check_signal_space(self, body_bytes):
        # Account for the new batch and some B-tree/SQLite frame overhead. A
        # filesystem reserve also covers concurrent writers and completion
        # metadata; only new admissions are checked, never ACKs or cleanup.
        needed = body_bytes + 128 * 1024
        try:
            filesystem = os.statvfs(self.path)
            wal_bytes = os.stat(str(self.path) + '-wal').st_size
        except OSError as exc:
            raise ReceiptAdmissionError('signal storage check failed') from exc
        if filesystem.f_bavail * filesystem.f_frsize < SIGNAL_DISK_RESERVE + needed:
            raise ReceiptAdmissionError('signal filesystem reserve')
        if wal_bytes + needed > SIGNAL_WAL_LIMIT:
            raise ReceiptAdmissionError('signal WAL reserve')

    def _execute_write(self, db, item, *, admitted_bytes=0):
        # Metadata headroom is never an increased ingestion quota. Check inside
        # the same writer transaction and isolate a full new append from ACKs.
        if item.new_receipt and not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        if item.new_receipt and not db.execute('SELECT 1 FROM receipts WHERE id=?', (item.params[0],)).fetchone():
            new_bytes = len(item.params[3]) + 128 * 1024
            if self._partition is not None:
                self._check_signal_space(len(item.params[3]) + admitted_bytes)
            db.execute('SAVEPOINT receipt_append')
            try:
                item.affected = db.execute(item.statement, item.params).rowcount
                used = db.execute('PRAGMA page_count').fetchone()[0] - db.execute('PRAGMA freelist_count').fetchone()[0]
                if used > self.max_pages:
                    raise ReceiptAdmissionError('Receipt journal full')
            except sqlite3.Error:
                if db.in_transaction:
                    db.execute('ROLLBACK TO receipt_append')
                    db.execute('RELEASE receipt_append')
                raise
            db.execute('RELEASE receipt_append')
            return new_bytes
        else:
            item.affected = db.execute(item.statement, item.params).rowcount
            return 0

    def write(self, statement, params, *, new_receipt=False):
        item = Write(statement, params, new_receipt=new_receipt)
        if not self.writer_ready.is_set():
            if self._writer_started.is_set():
                raise sqlite3.OperationalError("Receipt writer unavailable")
            with self.connection() as db:
                self._execute_write(db, item)
            return item.affected
        try:
            self.writes.put(item, timeout=0.1)
        except Full as exc:
            raise sqlite3.OperationalError("Receipt writer queue full") from exc
        if not item.done.wait(4):
            raise sqlite3.OperationalError("Receipt transaction timed out")
        if item.error is not None:
            raise item.error
        return item.affected

    def _write_replay(self, statement, params, stop):
        """Finish one known upstream result through the existing writer."""
        item = Write(statement, params)
        if not self._writer_started.is_set():
            with self.connection() as db:
                self._execute_write(db, item)
            return True
        return self._submit_background(self.writes, item, stop)

    def _submit_background(self, queue, item, stop):
        while self.writer_ready.is_set() and (stop is None or not stop.is_set()):
            try:
                queue.put(item, timeout=0.1)
                break
            except Full:
                continue
        else:
            return False
        # A queued item may still commit. Never enqueue it again while its
        # outcome is unknown or use a second writer to complete it.
        while not item.done.wait(0.2):
            if not self.writer_ready.is_set() or (stop is not None and stop.is_set()):
                return False
        if item.error is not None:
            raise item.error
        return True

    def _commit_batch(self, db, batch):
        try:
            with db:
                admitted_bytes = 0
                for item in batch:
                    try:
                        if self._partition is None:
                            self._execute_write(db, item)
                        else:
                            admitted_bytes += self._execute_write(db, item, admitted_bytes=admitted_bytes)
                    except ReceiptAdmissionError as exc:
                        item.error = exc
        except sqlite3.Error as exc:
            for item in batch:
                item.error = exc
        # Unexpected writer termination must not signal a successful commit.
        for item in batch:
            item.done.set()

    def run_writer(self, stop):
        with self._writer_start_lock:
            self._writer_started.set()
        with self.connection() as db:
            db.execute("PRAGMA wal_autocheckpoint=0")
            self.writer_ready.set()
            foreground = 0
            try:
                while not stop.is_set():
                    if self.prepare_requested.is_set():
                        # Reuse the sole writer between committed batches. A
                        # separate maintenance connection can otherwise starve
                        # forever on SQLITE_BUSY under continuous ingestion.
                        try:
                            self.prepare_indexes(db)
                        finally:
                            self.prepare_requested.clear()
                        if stop.is_set():
                            break
                    first = None
                    if foreground < WRITE_BATCHES_BEFORE_PRUNE:
                        try:
                            first = self.writes.get_nowait()
                        except Empty:
                            pass
                    if first is None:
                        try:
                            cleanup = self._prunes.get_nowait()
                        except Empty:
                            try:
                                first = self.writes.get(timeout=0.2)
                            except Empty:
                                continue
                        else:
                            if stop.is_set():
                                break
                            # Separate commits keep a cleanup error from
                            # rolling back receipt appends or delivery ACKs.
                            self._commit_batch(db, [cleanup])
                            foreground = 0
                            continue
                    batch = [first]
                    deadline = time.monotonic() + 0.02
                    while len(batch) < 12:
                        try:
                            batch.append(self.writes.get(timeout=max(0, deadline - time.monotonic())))
                        except Empty:
                            break
                    self._commit_batch(db, batch)
                    # Admit one small prune even when foreground traffic is
                    # continuous. Keep ACKs and appends ahead of new cleanup.
                    foreground = foreground + 1 if not self._prunes.empty() else 0
            finally:
                self.writer_ready.clear()

    def checkpoint(self, stop):
        with self.connection() as db:
            while not stop.wait(8):
                try:
                    busy, frames, done = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                    if (self._partition is not None and not busy and frames == done
                            and os.stat(str(self.path) + '-wal').st_size >= SIGNAL_WAL_LIMIT // 2):
                        # Reclaim allocated WAL frames only when immediately
                        # available. An active reader must never stall writers.
                        db.execute('PRAGMA busy_timeout=0')
                        db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                except (sqlite3.Error, OSError):
                    continue

    def _prune_candidates(self, cutoff):
        cleanup_indexes = {'receipts_delivered', 'receipts_rejected'}
        with self.connection() as db:
            db.execute('PRAGMA query_only=ON')
            if not cleanup_indexes <= self.indexes:
                # Large legacy queues can exceed the index preparation budget.
                # Advance through a covering primary-key page even when all of
                # its receipts must be kept.
                query = 'SELECT id FROM receipts'
                params = ()
                if self._prune_after is not None:
                    query += ' WHERE id > ?'
                    params = (self._prune_after,)
                limit = PRUNE_SCAN_ROWS * 2
                rows = db.execute(query + ' ORDER BY id LIMIT ?', (*params, limit)).fetchall()
                candidates = [row[0] for row in rows]
                selected = []
                if candidates:
                    marks = ','.join('?' for _ in candidates)
                    selected = [row[0] for row in db.execute(
                        f'SELECT id FROM receipts WHERE id IN ({marks}) AND {PRUNE_ELIGIBLE}',
                        (*candidates, cutoff, cutoff),
                    )]
                return selected, rows[-1][0] if len(rows) == limit else None, {}

            selected, after_completion = [], {}
            for name, column in (('receipts_delivered', 'delivered_at'), ('receipts_rejected', 'rejected_at')):
                query = (f'SELECT id,{column},rowid,replica_due_at,replicated_at '
                         f'FROM receipts INDEXED BY {name} WHERE {column} < ?')
                params = (cutoff,)
                rows = []
                if (after := self._prune_after_completion.get(column)) is not None:
                    # Resume equal timestamps via the index rowid tie-breaker
                    # without rescanning earlier equal-timestamp entries.
                    rows = db.execute(query + f' AND {column} = ? AND rowid > ? ORDER BY rowid LIMIT ?',
                                      (*params, *after, PRUNE_SCAN_ROWS)).fetchall()
                    query += f' AND {column} > ?'
                    params += after[:1]
                remaining = PRUNE_SCAN_ROWS - len(rows)
                if remaining:
                    rows.extend(db.execute(query + f' ORDER BY {column},rowid LIMIT ?', (*params, remaining)))
                selected.extend(ident for ident, _, _, due, replicated in rows if due is None or replicated is not None)
                if len(rows) == PRUNE_SCAN_ROWS:
                    after_completion[column] = rows[-1][1:3]
        return list(dict.fromkeys(selected)), None, after_completion

    @staticmethod
    def _prune_write(ids, cutoff):
        marks = ','.join('?' for _ in ids)
        return Write(f'DELETE FROM receipts WHERE id IN ({marks}) AND {PRUNE_ELIGIBLE}', (*ids, cutoff, cutoff))

    def _prune_batches(self, ids):
        marks = ','.join('?' for _ in ids)
        with self.connection() as db:
            db.execute('PRAGMA query_only=ON')
            # SQLite gets length(BLOB) from the record header without
            # materializing the payload. Close this read before enqueueing.
            sizes = dict(db.execute(f'SELECT id,length(body) FROM receipts WHERE id IN ({marks})', ids))
        batch, size = [], 0
        for ident in ids:
            if ident not in sizes:
                continue
            length = sizes[ident]
            if batch and (len(batch) == PRUNE_WRITE_ROWS or size + length > PRUNE_WRITE_BYTES):
                yield batch
                batch, size = [], 0
            batch.append(ident)
            size += length
        if batch:
            yield batch

    def _prune_selected(self, ids, cutoff, stop):
        with self._writer_start_lock:
            if not self._writer_started.is_set():
                if stop is not None and stop.is_set():
                    return False
                with self.connection() as db:
                    self._execute_write(db, self._prune_write(ids, cutoff))
                return True
        for batch in self._prune_batches(ids):
            item = self._prune_write(batch, cutoff)
            if not self._submit_background(self._prunes, item, stop):
                return False
        return True

    def prune(self, cutoff, *, stop=None):
        ids, after, after_completion = self._prune_candidates(cutoff)
        if not ids or self._prune_selected(ids, cutoff, stop):
            # Keep the page on cancellation or failure. Already-deleted rows
            # are harmless on retry, and rows owing a peer are rechecked.
            self._prune_after = after
            self._prune_after_completion = after_completion

    def maintenance(self, stop):
        """Reclaim acknowledged receipts fast enough to keep up with ingestion.

        Keep the normal 24-hour replay window. Under bounded-journal pressure,
        completed payloads can be discarded after five minutes: their upstream
        has already acknowledged them. Pending receipts are never removed.
        """
        next_index_attempt = 0
        while not stop.is_set():
            try:
                if not self.indexes_ready and time.monotonic() >= next_index_attempt:
                    next_index_attempt = time.monotonic() + INDEX_RETRY_SECONDS
                    self.prepare_requested.set()
                if self.prepare_requested.is_set():
                    # Keep this flag set through DDL/commit. Do not contend with
                    # the writer's preparation using another cleanup connection.
                    stop.wait(1)
                    continue
                with self.connection() as db:
                    pages = db.execute("PRAGMA page_count").fetchone()[0]
                    free = db.execute("PRAGMA freelist_count").fetchone()[0]
                retention = PRESSURE_RETENTION if pages - free > self.max_pages * 0.75 else RETENTION
                self.prune(time.time() - retention, stop=stop)
            except sqlite3.Error:
                pass
            stop.wait(1)

    def run(self, route, forward, stop, *, diagnostics=False):
        burst = 0
        next_report = {False: 0.0, True: 0.0}

        def report(stage, outcome, *, started=None, attempts=None, upstream=None, status=None, sql_code=None):
            if not diagnostics:
                return
            # Keep successful or idle progress from hiding replay failures, and
            # bound each stream independently to one event per route per minute.
            issue = outcome in ("retry", "rejected", "sqlite_error")
            now = time.monotonic()
            if now < next_report[issue]:
                return
            next_report[issue] = now + REPLAY_REPORT_SECONDS
            if attempts is None:
                attempt_bucket = None
            elif attempts == 0:
                attempt_bucket = "first"
            elif attempts < 6:
                attempt_bucket = "retry"
            else:
                attempt_bucket = "backoff_capped"
            log = REPLAY_LOG.warning if issue else REPLAY_LOG.info
            log(
                "OTLP replay route=%s stage=%s outcome=%s elapsed_ms=%s attempt_bucket=%s "
                "raw_http=%s normalized_http=%s normalization=%s sqlite_error_code=%s",
                route, stage, outcome, round((now - started) * 1000) if started is not None else None,
                attempt_bucket, upstream.raw_status if upstream else None, status,
                upstream.normalization if upstream else None, sql_code,
            )
        pending = """SELECT id, tenant, body, attempts FROM receipts
                     WHERE route=? AND delivered_at IS NULL AND rejected_at IS NULL
                       AND due_at <= ?"""
        oldest = " ORDER BY due_at LIMIT 1"
        while not stop.is_set():
            if 'receipts_due' not in self.indexes:
                report("select", "waiting_for_index")
                stop.wait(1)
                continue
            started = time.monotonic() if diagnostics else None
            stage, attempts, upstream, status = "select", None, None, None
            try:
                now = time.time()
                with self.connection() as db:
                    entry = None
                    if burst < RECENT_BURST:
                        # Keep live traffic moving while sharing time with the backlog.
                        entry = db.execute(
                            pending + " AND attempts=0 AND due_at>=?" + oldest,
                            (route, now, now - RECENT_SECONDS),
                        ).fetchone()
                    if entry is None:
                        burst = 0
                        entry = db.execute(pending + oldest, (route, now)).fetchone()
                    else:
                        burst += 1
                if entry is None:
                    report(stage, "idle", started=started)
                    self.wakeup.wait(0.5)
                    self.wakeup.clear()
                    continue
                if stop.is_set() or (self._writer_started.is_set() and not self.writer_ready.is_set()):
                    return
                ident, tenant, body, attempts = entry
                stage = "forward"
                if diagnostics:
                    upstream = ReplayHTTP()
                    status, payload = forward(route, tenant, body, diagnostic=upstream)
                else:
                    status, payload = forward(route, tenant, body)
                # Tempo may encode an empty partial_success submessage.
                stage = "commit"
                success = 200 <= status < 300
                stamp = time.time()
                if success and payload in (b"", b"\x0a\x00"):
                    transition, params = "delivered_at=?", (stamp, ident)
                    outcome = "delivered"
                elif success or status in PERMANENT_FAILURES:
                    # Do not resend samples accepted by a partial success.
                    transition, params = "rejected_at=?", (stamp, ident)
                    outcome = "rejected"
                else:
                    transition = "attempts=?, due_at=?"
                    params = (attempts + 1, stamp + min(60, 2 ** min(attempts, 6)), ident)
                    outcome = "retry"
                del entry, body, payload
                statement = ("UPDATE receipts SET " + transition
                             + " WHERE id=? AND delivered_at IS NULL AND rejected_at IS NULL")
                while True:
                    try:
                        if not self._write_replay(statement, params, stop):
                            return
                        break
                    except sqlite3.Error as error:
                        # The upstream response is known. Retry the same local
                        # state transition, including its original timestamps.
                        report(stage, "sqlite_error", started=started, attempts=attempts, upstream=upstream,
                               status=status, sql_code=getattr(error, "sqlite_errorcode", None))
                        if stop.wait(1):
                            return
                report(stage, outcome, started=started, attempts=attempts, upstream=upstream, status=status)
            except sqlite3.Error as error:
                report(stage, "sqlite_error", started=started, attempts=attempts, upstream=upstream,
                       status=status, sql_code=getattr(error, "sqlite_errorcode", None))
                # Retain existing receipts and retry after a transient disk error.
                stop.wait(1)


def _unique_items(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError('Duplicate journal signal limit')
    return result


def validate_signal_limits(limits):
    """Normalize the worker/gateway profile expressed in transaction MiB."""
    if (not isinstance(limits, dict) or limits.keys() != SIGNAL_ROUTES.keys()
            or any(type(limit) is not int or limit < 8 for limit in limits.values())
            or sum(limits.values()) > LEGACY_LIMIT // MIB):
        raise ValueError(f'{SIGNAL_LIMITS_ENV} must set metrics/logs/traces in MiB (each >=8, total <=2048)')
    return {signal: limits[signal] for signal in SIGNAL_ROUTES}


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _create_signal_directory(directory, anchor, limits):
    # Publish a complete catalog and empty SQLite schemas in one durable
    # rename. No requests can enter staged files, even if startup is killed.
    fs = os.statvfs(directory.parent)
    needed = sum(limits.values()) * MIB + len(limits) * (METADATA_HEADROOM + SIGNAL_WAL_LIMIT)
    if fs.f_bavail * fs.f_frsize < SIGNAL_DISK_RESERVE + needed:
        raise ValueError('Insufficient filesystem reserve to activate signal journals')
    identities = {signal: uuid.uuid4().hex for signal in SIGNAL_ROUTES}
    raw = json.dumps({'version': 1, 'limits': limits, 'identities': identities}, sort_keys=True).encode()
    with tempfile.TemporaryDirectory(prefix='.otlp-signal-init-', dir=directory.parent) as temp:
        stage = Path(temp) / 'catalog'
        stage.mkdir(mode=0o700)
        for signal, identity in identities.items():
            path = stage / f'{signal}.sqlite'
            with Journal(path, size_limit=limits[signal] * MIB, partition=identity,
                         initialize_partition=True) as journal:
                if not journal.indexes_ready:
                    raise ValueError('Could not prepare empty signal journal indexes')
            with path.open('rb') as stream:
                os.fsync(stream.fileno())
        with (stage / SIGNAL_CATALOG).open('xb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        witness = Path(temp) / 'activation'
        with witness.open('xb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(_catalog_digest(raw))
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(stage)
        stage.rename(directory)
        _sync_directory(directory.parent)
        # A separate witness makes loss of the entire signal directory fail
        # closed. If killed between these two publications, an orphan catalog
        # also fails closed; neither state can acknowledge any signal writes.
        os.link(witness, anchor)
        _sync_directory(directory.parent)


def _catalog_digest(raw):
    return (hashlib.sha256(raw).hexdigest() + '\n').encode('ascii')


@contextmanager
def _lock_activation(anchor):
    # Native restore takes LOCK_EX on the same inode while a gateway is
    # stopped. Online backup may take another shared lock.
    with os.fdopen(os.open(anchor, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as witness:
        fcntl.flock(witness.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        if not os.path.samestat(os.fstat(witness.fileno()), anchor.lstat()) or not anchor.is_file():
            raise ValueError('Signal journal activation witness changed during open')
        yield witness


def _catalog_identities(directory, witness, limits):
    marker = directory / SIGNAL_CATALOG
    if directory.is_symlink() or marker.is_symlink() or not marker.is_file():
        raise ValueError('Invalid signal journal catalog')
    with marker.open('rb') as stream:
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError('Invalid signal journal catalog size')
    if witness.read(66) != _catalog_digest(raw):
        raise ValueError('Signal journal activation witness does not match its catalog')
    catalog = json.loads(raw, object_pairs_hook=_unique_items)
    if not isinstance(catalog, dict) or catalog.keys() != {'version', 'limits', 'identities'}:
        raise ValueError('Invalid signal journal catalog schema')
    if (type(catalog['version']) is not int or catalog['version'] != 1
            or validate_signal_limits(catalog['limits']) != limits):
        raise ValueError('Signal journal profile change requires an explicit migration')
    identities = catalog['identities']
    if (not isinstance(identities, dict) or identities.keys() != SIGNAL_ROUTES.keys()
            or any(not isinstance(ident, str) or len(ident) != 32 for ident in identities.values())
            or len(set(identities.values())) != len(identities)):
        raise ValueError('Invalid signal journal identities')
    return identities


class PartitionedJournal:
    """Keep old receipt owners and route new identities into independent WALs."""

    def __init__(self, legacy, signals):
        self.legacy = legacy
        self.signals = signals
        self.workers = ((legacy, tuple(ROUTE_SIGNAL)), *(
            (signals[signal], routes) for signal, routes in SIGNAL_ROUTES.items()
        ))

    @property
    def ready(self):
        return all(store.ready for store, _ in self.workers)

    def append(self, tenant, route, data, *, replicate=False):
        ident = receipt_id(tenant, route, data)
        if self.legacy.retain_existing(ident, replicate=replicate):
            return self.legacy, ident
        store = self.signals[ROUTE_SIGNAL[route]]
        store._append(ident, tenant, route, data, replicate=replicate)
        return store, ident

    def replicated(self, receipt):
        store, ident = receipt
        store.replicated(ident)

    def pending_age(self, tenant, routes):
        routes = tuple(routes)
        routed = {}
        for route in routes:
            routed.setdefault(ROUTE_SIGNAL[route], []).append(route)
        # Inspect the union. Unavailable SQLite/indexes propagate to the same
        # strict 503 policy as one store; an unrelated lane cannot stale a read.
        ages = [self.legacy.pending_age(tenant, routes)]
        ages.extend(self.signals[signal].pending_age(tenant, scoped) for signal, scoped in routed.items())
        return max(ages)


@contextmanager
def open_journal(path, signal_limits=None, *, keep_open=True, prepare=False):
    """Open a legacy or split gateway without moving any receipt or WAL."""
    path = Path(path)
    directory = path.with_name(path.name + '.signals')
    anchor = path.with_name(path.name + '.signals.active')
    active = os.path.lexists(directory)
    if active != os.path.lexists(anchor):
        raise ValueError('Signal journal directory and activation witness must both be present')
    if signal_limits is None:
        if active:
            raise ValueError(f'An active signal journal requires {SIGNAL_LIMITS_ENV}')
        with Journal(path, keep_open=keep_open, prepare=prepare) as journal:
            yield journal
        return

    limits = validate_signal_limits(json.loads(signal_limits, object_pairs_hook=_unique_items))
    if path.is_symlink() or (active and not path.is_file()):
        raise ValueError('The retained legacy journal is missing or invalid')
    # Release the activation lock only after every SQLite keeper closes,
    # including the legacy keeper opened before first publication.
    with ExitStack() as activation, ExitStack() as databases:
        if active:
            witness = activation.enter_context(_lock_activation(anchor))
            identities = _catalog_identities(directory, witness, limits)
        legacy = databases.enter_context(Journal(path, keep_open=keep_open, prepare=prepare, require_existing=active))
        if not active:
            _create_signal_directory(directory, anchor, limits)
            witness = activation.enter_context(_lock_activation(anchor))
            identities = _catalog_identities(directory, witness, limits)
        signals = {}
        for signal, identity in identities.items():
            leaf = directory / f'{signal}.sqlite'
            if leaf.is_symlink() or not leaf.is_file():
                raise ValueError('An activated signal journal is missing or invalid')
            signals[signal] = databases.enter_context(Journal(leaf, size_limit=limits[signal] * MIB,
                partition=identity, keep_open=keep_open, prepare=prepare))
        yield PartitionedJournal(legacy, signals)
