"""Durable local receipt and replay queue for the OTLP gateway."""

import hashlib
import logging
import math
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from queue import Empty, Full, Queue
from threading import Event

RETENTION = 24 * 60 * 60
PRESSURE_RETENTION = 5 * 60
RECENT_SECONDS = 60
RECENT_BURST = 4
REPLAY_REPORT_SECONDS = 60
REPLAY_LOG = logging.getLogger('platform.otlp.replay')
PERMANENT_FAILURES = {400, 413, 415, 422}
METADATA_HEADROOM = 8 * 1024**2
INDEX_ROW_LIMIT = 50_000
INDEX_WORK_LIMIT = 8_000_000
INDEX_SECONDS = 30.0
INDEX_RETRY_SECONDS = 60
INDEXES = {
    'receipts_due': 'ON receipts(due_at) WHERE delivered_at IS NULL',
    'receipts_delivered': 'ON receipts(delivered_at) WHERE delivered_at IS NOT NULL',
    'receipts_replica_due': 'ON receipts(replica_due_at) WHERE replica_due_at IS NOT NULL AND replicated_at IS NULL',
    'receipts_rejected': 'ON receipts(rejected_at) WHERE rejected_at IS NOT NULL',
    'receipts_freshness': 'ON receipts(tenant,route,accepted_at) WHERE delivered_at IS NULL AND rejected_at IS NULL',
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


def receipt_id(tenant, route, data):
    digest = hashlib.sha256(f"{tenant}\n{route}\n".encode())
    digest.update(data)
    return digest.hexdigest()


class Journal:
    def __init__(self, path, *, size_limit=2 * 1024**3, keep_open=False, prepare=True):
        self.path = path
        self.max_pages = size_limit // 4096
        self.wakeup = Event()
        self.writes = Queue(maxsize=48)
        self._writer_started = Event()
        self.writer_ready = Event()
        self.prepare_requested = Event()
        self._keeper = None
        self.indexes = set()
        self._prune_after = None
        db = self._connect()
        try:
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
            for name, definition in INDEXES.items():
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
        db = sqlite3.connect(self.path, timeout=3)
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
        now = time.time()
        self.write(
            """INSERT INTO receipts(id, tenant, route, body, due_at, accepted_at, replica_due_at)
               VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET
               replica_due_at=COALESCE(receipts.replica_due_at, excluded.replica_due_at)""",
            (ident, tenant, route, data, now, now, now if replicate else None),
            new_receipt=True,
        )
        self.wakeup.set()
        return ident

    def replicated(self, ident):
        self.write("UPDATE receipts SET replicated_at=? WHERE id=?", (time.time(), ident))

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
                    self.replicated(ident)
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

    def _execute_write(self, db, item):
        # Metadata headroom is never an increased ingestion quota. Check inside
        # the same writer transaction and isolate a full new append from ACKs.
        if item.new_receipt and not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        if item.new_receipt and not db.execute('SELECT 1 FROM receipts WHERE id=?', (item.params[0],)).fetchone():
            db.execute('SAVEPOINT receipt_append')
            try:
                db.execute(item.statement, item.params)
                used = db.execute('PRAGMA page_count').fetchone()[0] - db.execute('PRAGMA freelist_count').fetchone()[0]
                if used > self.max_pages:
                    raise sqlite3.OperationalError('Receipt journal full')
            except sqlite3.Error:
                if db.in_transaction:
                    db.execute('ROLLBACK TO receipt_append')
                    db.execute('RELEASE receipt_append')
                raise
            db.execute('RELEASE receipt_append')
        else:
            db.execute(item.statement, item.params)

    def write(self, statement, params, *, new_receipt=False):
        item = Write(statement, params, new_receipt=new_receipt)
        if not self.writer_ready.is_set():
            if self._writer_started.is_set():
                raise sqlite3.OperationalError("Receipt writer unavailable")
            with self.connection() as db:
                self._execute_write(db, item)
            return
        try:
            self.writes.put(item, timeout=0.1)
        except Full as exc:
            raise sqlite3.OperationalError("Receipt writer queue full") from exc
        if not item.done.wait(4):
            raise sqlite3.OperationalError("Receipt transaction timed out")
        if item.error is not None:
            raise item.error

    def _write_replay(self, statement, params, stop):
        """Finish one known upstream result through the existing writer."""
        item = Write(statement, params)
        if not self._writer_started.is_set():
            with self.connection() as db:
                self._execute_write(db, item)
            return True
        while self.writer_ready.is_set() and not stop.is_set():
            try:
                self.writes.put(item, timeout=0.1)
                break
            except Full:
                continue
        else:
            return False
        # A queued write can still commit after a producer's four-second
        # response deadline. Keep this item, and its route, until definitive.
        while not item.done.wait(0.2):
            if stop.is_set() or not self.writer_ready.is_set():
                return False
        if item.error is not None:
            raise item.error
        return True

    def run_writer(self, stop):
        self._writer_started.set()
        with self.connection() as db:
            db.execute("PRAGMA wal_autocheckpoint=0")
            self.writer_ready.set()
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
                    try:
                        batch = [self.writes.get(timeout=0.2)]
                    except Empty:
                        continue
                    deadline = time.monotonic() + 0.02
                    while len(batch) < 12:
                        try:
                            batch.append(self.writes.get(timeout=max(0, deadline - time.monotonic())))
                        except Empty:
                            break
                    try:
                        with db:
                            for item in batch:
                                try:
                                    self._execute_write(db, item)
                                except sqlite3.OperationalError as exc:
                                    if item.new_receipt and str(exc) == 'Receipt journal full':
                                        item.error = exc
                                    else:
                                        raise
                    except sqlite3.Error as exc:
                        for item in batch:
                            item.error = exc
                    # Unexpected writer termination must not signal a
                    # successful transaction to callers.
                    for item in batch:
                        item.done.set()
            finally:
                self.writer_ready.clear()

    def checkpoint(self, stop):
        with self.connection() as db:
            while not stop.wait(8):
                try:
                    db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                except sqlite3.Error:
                    continue

    def prune(self, cutoff):
        # Never batch cleanup with incoming writes. At the hard size limit an
        # INSERT can fail and roll back the entire writer batch, including DELETE.
        cleanup_indexes = {'receipts_delivered', 'receipts_rejected'}
        if not cleanup_indexes <= self.indexes:
            # A large legacy queue can be above the index preparation budget.
            # Walk bounded primary-key pages so completed receipts can drain
            # without a cleanup index or an unbounded table scan. Read no bodies;
            # recheck retention and peer obligations inside the DELETE itself.
            with self.connection() as db:
                query = 'SELECT id FROM receipts'
                params = ()
                if self._prune_after is not None:
                    query += ' WHERE id > ?'
                    params = (self._prune_after,)
                rows = db.execute(query + ' ORDER BY id LIMIT 512', params).fetchall()
                if rows:
                    ids = [row[0] for row in rows]
                    db.execute('DELETE FROM receipts WHERE id IN (' + ','.join('?' for _ in ids) +
                        ') AND (delivered_at < ? OR rejected_at < ?) '
                        'AND (replica_due_at IS NULL OR replicated_at IS NOT NULL)',
                        (*ids, cutoff, cutoff))
                after = rows[-1][0] if len(rows) == 512 else None
            # A failed transaction must not skip the page on the next attempt.
            self._prune_after = after
            return
        with self.connection() as db:
            branches, params = [], []
            for name, column in (('receipts_delivered', 'delivered_at'), ('receipts_rejected', 'rejected_at')):
                branches.append(f'''SELECT id FROM (
                    SELECT id FROM receipts INDEXED BY {name} WHERE {column} < ?
                    AND (replica_due_at IS NULL OR replicated_at IS NOT NULL)
                    ORDER BY {column} LIMIT 256)''')
                params.append(cutoff)
            db.execute(
                'DELETE FROM receipts WHERE id IN (' + ' UNION ALL '.join(branches) + ')', params,
            )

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
                self.prune(time.time() - retention)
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
