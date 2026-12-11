"""Durable local receipt and replay queue for the OTLP gateway."""

import hashlib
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
PERMANENT_FAILURES = {400, 413, 415, 422}


@dataclass
class Write:
    statement: str
    params: tuple
    done: Event = field(default_factory=Event)
    error: sqlite3.Error | None = None


def receipt_id(tenant, route, data):
    digest = hashlib.sha256(f"{tenant}\n{route}\n".encode())
    digest.update(data)
    return digest.hexdigest()


class Journal:
    def __init__(self, path, *, size_limit=2 * 1024**3):
        self.path = path
        self.max_pages = size_limit // 4096
        self.wakeup = Event()
        self.writes = Queue(maxsize=48)
        self.writer_ready = Event()
        with self.connection() as db:
            db.execute("PRAGMA page_size=4096")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS receipts (
                    id TEXT PRIMARY KEY,
                    tenant TEXT NOT NULL,
                    route TEXT NOT NULL,
                    body BLOB NOT NULL,
                    delivered_at REAL,
                    due_at REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS receipts_due ON receipts(due_at)
                    WHERE delivered_at IS NULL;
                CREATE INDEX IF NOT EXISTS receipts_delivered ON receipts(delivered_at)
                    WHERE delivered_at IS NOT NULL;
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {
                column[1] for column in db.execute("PRAGMA table_info(receipts)")
            }
            if "rejected_at" not in columns:
                db.execute("ALTER TABLE receipts ADD COLUMN rejected_at REAL")
            for name, kind in (("accepted_at", "REAL"), ("replica_due_at", "REAL"),
                               ("replicated_at", "REAL"), ("replica_attempts", "INTEGER NOT NULL DEFAULT 0")):
                if name not in columns:
                    db.execute(f"ALTER TABLE receipts ADD COLUMN {name} {kind}")
            # Legacy pending rows have no acceptance timestamp. Record the
            # first observation once, so retries/restarts cannot hide a stuck
            # pre-upgrade backlog from query freshness failover indefinitely.
            db.execute('UPDATE receipts SET accepted_at=? WHERE accepted_at IS NULL '
                       'AND delivered_at IS NULL AND rejected_at IS NULL', (time.time(),))
            db.execute("CREATE INDEX IF NOT EXISTS receipts_replica_due ON receipts(replica_due_at) "
                       "WHERE replica_due_at IS NOT NULL AND replicated_at IS NULL")
            db.execute(
                "CREATE INDEX IF NOT EXISTS receipts_rejected ON receipts(rejected_at)"
                " WHERE rejected_at IS NOT NULL"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS receipts_signal_due ON receipts(route, due_at)"
                " WHERE delivered_at IS NULL AND rejected_at IS NULL"
            )
            db.execute('CREATE INDEX IF NOT EXISTS receipts_freshness ON receipts(tenant,route,accepted_at) '
                       'WHERE delivered_at IS NULL AND rejected_at IS NULL')

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=3)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute(f"PRAGMA max_page_count={self.max_pages:d}")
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
        with self.connection() as db:
            row = db.execute("SELECT MIN(accepted_at) FROM receipts WHERE tenant=? "
                "AND route IN (" + ",".join("?" for _ in routes) + ") "
                "AND delivered_at IS NULL AND rejected_at IS NULL", (tenant, *routes)).fetchone()
        return max(0, time.time()-row[0]) if row and row[0] is not None else 0

    def write(self, statement, params):
        if not self.writer_ready.is_set():
            with self.connection() as db:
                db.execute(statement, params)
            return
        item = Write(statement, params)
        try:
            self.writes.put(item, timeout=0.1)
        except Full as exc:
            raise sqlite3.OperationalError("Receipt writer queue full") from exc
        if not item.done.wait(4):
            raise sqlite3.OperationalError("Receipt transaction timed out")
        if item.error is not None:
            raise item.error

    def run_writer(self, stop):
        with self.connection() as db:
            db.execute("PRAGMA wal_autocheckpoint=0")
            self.writer_ready.set()
            try:
                while not stop.is_set():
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
                                db.execute(item.statement, item.params)
                    except sqlite3.Error as exc:
                        for item in batch:
                            item.error = exc
                    finally:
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
        with self.connection() as db:
            db.execute(
                """DELETE FROM receipts WHERE id IN (
                       SELECT id FROM (
                           SELECT id FROM receipts WHERE delivered_at < ?
                             AND (replica_due_at IS NULL OR replicated_at IS NOT NULL)
                             ORDER BY delivered_at LIMIT 256
                       ) UNION ALL SELECT id FROM (
                           SELECT id FROM receipts WHERE rejected_at < ?
                             AND (replica_due_at IS NULL OR replicated_at IS NOT NULL)
                             ORDER BY rejected_at LIMIT 256
                       )
                   )""",
                (cutoff, cutoff),
            )

    def maintenance(self, stop):
        """Reclaim acknowledged receipts fast enough to keep up with ingestion.

        Keep the normal 24-hour replay window. Under bounded-journal pressure,
        completed payloads can be discarded after five minutes: their upstream
        has already acknowledged them. Pending receipts are never removed.
        """
        while not stop.is_set():
            try:
                with self.connection() as db:
                    pages = db.execute("PRAGMA page_count").fetchone()[0]
                    free = db.execute("PRAGMA freelist_count").fetchone()[0]
                retention = PRESSURE_RETENTION if pages - free > self.max_pages * 0.75 else RETENTION
                self.prune(time.time() - retention)
            except sqlite3.Error:
                pass
            stop.wait(1)

    def run(self, route, forward, stop):
        burst = 0
        pending = """SELECT id, tenant, body, attempts FROM receipts
                     WHERE route=? AND delivered_at IS NULL AND rejected_at IS NULL
                       AND due_at <= ?"""
        oldest = " ORDER BY due_at LIMIT 1"
        while not stop.is_set():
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
                    self.wakeup.wait(0.5)
                    self.wakeup.clear()
                    continue
                ident, tenant, body, attempts = entry
                status, payload = forward(route, tenant, body)
                # Tempo may encode an empty partial_success submessage.
                success = 200 <= status < 300
                if success and payload in (b"", b"\x0a\x00"):
                    self.write("UPDATE receipts SET delivered_at=? WHERE id=?", (time.time(), ident))
                elif success or status in PERMANENT_FAILURES:
                    # Do not resend samples accepted by a partial success.
                    self.write("UPDATE receipts SET rejected_at=? WHERE id=?", (time.time(), ident))
                else:
                    self.write(
                        "UPDATE receipts SET attempts=?, due_at=? WHERE id=?",
                        (attempts + 1, time.time() + min(60, 2 ** min(attempts, 6)), ident),
                    )
            except sqlite3.Error:
                # Retain existing receipts and retry after a transient disk error.
                stop.wait(1)
