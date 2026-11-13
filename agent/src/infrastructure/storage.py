import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .errors import AgentError
from .process import stop_group


class Receipts:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root = root
        self.path = root / "commands.sqlite3"
        with self.connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS commands (
                id TEXT PRIMARY KEY, digest TEXT NOT NULL, status TEXT NOT NULL,
                created REAL NOT NULL, started REAL, finished REAL, pid INTEGER,
                process_stamp TEXT, exit_code INTEGER, error TEXT, output BLOB NOT NULL DEFAULT X'',
                truncated INTEGER NOT NULL DEFAULT 0, cancel_requested INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, manifest TEXT NOT NULL, digest TEXT NOT NULL);
            """)
        os.chmod(self.path, 0o600)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            yield db

    def get(self, identity):
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM commands WHERE id=?", (identity,)
            ).fetchone()
        if row is None:
            raise AgentError(404, "Unknown command")
        return dict(row)

    def update(self, identity, **fields):
        with self.connect() as db:
            db.execute(
                "UPDATE commands SET "
                + ",".join(f"{key}=?" for key in fields)
                + " WHERE id=?",
                (*fields.values(), identity),
            )

    def public(self, identity):
        row = self.get(identity)
        return {
            "commandId": row["id"],
            "status": row["status"],
            "createdAt": row["created"],
            "startedAt": row["started"],
            "finishedAt": row["finished"],
            "exitCode": row["exit_code"],
            "error": row["error"],
            "outputBytes": len(row["output"]),
            "truncated": bool(row["truncated"]),
        }

    def recover(self):
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM commands WHERE status IN ('queued','running')"
            ).fetchall()
        for row in rows:
            if row["pid"]:
                stop_group(row["pid"], row["process_stamp"])
            self.update(
                row["id"],
                status="needs_attention",
                finished=time.time(),
                error="Agent restarted before durable completion; reconcile external side effects before retry",
            )
