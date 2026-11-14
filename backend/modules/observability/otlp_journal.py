"""Durable local receipt and replay queue for the OTLP gateway."""

import hashlib
import sqlite3
import time
from contextlib import contextmanager
from threading import Event

RETENTION = 24 * 60 * 60
PERMANENT_FAILURES = {400, 413, 415, 422}


def receipt_id(tenant, route, data):
    digest = hashlib.sha256(f"{tenant}\n{route}\n".encode())
    digest.update(data)
    return digest.hexdigest()


class Journal:
    def __init__(self, path, *, size_limit=2 * 1024**3):
        self.path = path
        self.max_pages = size_limit // 4096
        self.wakeup = Event()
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
            db.execute(
                "CREATE INDEX IF NOT EXISTS receipts_pending ON receipts(due_at)"
                " WHERE delivered_at IS NULL AND rejected_at IS NULL"
            )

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

    def append(self, tenant, route, data):
        ident = receipt_id(tenant, route, data)
        with self.connection() as db:
            db.execute(
                """INSERT INTO receipts(id, tenant, route, body, due_at)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING""",
                (ident, tenant, route, data, time.time()),
            )
        self.wakeup.set()

    def run(self, forward, stop):
        cleanup_at = 0
        while not stop.is_set():
            try:
                now = time.time()
                with self.connection() as db:
                    if now >= cleanup_at:
                        db.execute(
                            "DELETE FROM receipts WHERE delivered_at < ? OR rejected_at < ?",
                            (now - RETENTION, now - RETENTION),
                        )
                        cleanup_at = now + 60
                    entry = db.execute(
                        """SELECT id, tenant, route, body, attempts FROM receipts
                           WHERE delivered_at IS NULL AND rejected_at IS NULL AND due_at <= ?
                           ORDER BY due_at LIMIT 1""",
                        (now,),
                    ).fetchone()
                if entry is None:
                    self.wakeup.wait(0.5)
                    self.wakeup.clear()
                    continue
                ident, tenant, route, body, attempts = entry
                status, payload = forward(route, tenant, body)
                with self.connection() as db:
                    # OTLP protobuf may encode a successful empty partial_success
                    # submessage (field 1) explicitly, as Tempo does.
                    if 200 <= status < 300 and payload in (b"", b"\x0a\x00"):
                        db.execute(
                            "UPDATE receipts SET delivered_at=? WHERE id=?",
                            (time.time(), ident),
                        )
                    elif status in PERMANENT_FAILURES:
                        db.execute(
                            "UPDATE receipts SET rejected_at=? WHERE id=?",
                            (time.time(), ident),
                        )
                    else:
                        db.execute(
                            "UPDATE receipts SET attempts=?, due_at=? WHERE id=?",
                            (
                                attempts + 1,
                                time.time() + min(60, 2 ** min(attempts, 6)),
                                ident,
                            ),
                        )
            except sqlite3.Error:
                # Retain existing receipts and retry after a transient disk error.
                stop.wait(1)
