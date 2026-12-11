"""Online snapshots of the observability receipt database."""

import os
import shutil
import sqlite3
import tarfile
import tempfile
import time
from contextlib import closing
from pathlib import Path

FILENAME = "receipts.sqlite"
MAX_DATABASE_BYTES = 2 * 1024**3


def journal_path(root):
    directory = root / "volume-otlp-journal"
    path = directory / FILENAME
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError("Observability journal is not available")
    return path


def snapshot_journal(root, archive):
    source = journal_path(root)
    deadline = time.monotonic() + 180

    def check_deadline(*_):
        if time.monotonic() >= deadline:
            raise TimeoutError("Journal snapshot exceeded its deadline")

    with tempfile.TemporaryDirectory(dir=archive.parent) as directory:
        temp = Path(directory)
        database = temp / FILENAME
        with (
            closing(
                sqlite3.connect(source.absolute().as_uri() + "?mode=ro", uri=True)
            ) as live,
            closing(sqlite3.connect(database)) as copy,
        ):
            live.backup(copy, pages=256, progress=check_deadline)
        if not 0 < database.stat().st_size <= MAX_DATABASE_BYTES:
            raise ValueError("Unexpected journal snapshot size")
        pending = temp / "backup.tar.gz"
        with tarfile.open(pending, "w:gz", compresslevel=3) as output:
            output.add(database, arcname=FILENAME)
        pending.chmod(0o600)
        with pending.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(pending, archive)


def restore_journal(root, archive):
    target = journal_path(root)
    with tempfile.TemporaryDirectory(dir=archive.parent) as directory:
        database = Path(directory) / FILENAME
        with tarfile.open(archive, "r|gz") as source:
            member = source.next()
            if (
                member is None
                or member.name != FILENAME
                or not member.isfile()
                or not 0 < member.size <= MAX_DATABASE_BYTES
            ):
                raise ValueError("Invalid journal snapshot")
            with source.extractfile(member) as reader, database.open("xb") as out:
                shutil.copyfileobj(reader, out, length=1024 * 1024)
            if source.next() is not None or database.stat().st_size != member.size:
                raise ValueError("Invalid journal archive")
        with closing(sqlite3.connect(target, timeout=30, uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA max_page_count=524288")
            db.execute(
                "ATTACH DATABASE ? AS snapshot",
                (database.absolute().as_uri() + "?mode=ro&immutable=1",),
            )
            source_columns = {row[1] for row in db.execute("PRAGMA snapshot.table_info(receipts)")}
            target_columns = {row[1] for row in db.execute("PRAGMA main.table_info(receipts)")}
            ha_columns = {"accepted_at", "replica_due_at", "replicated_at", "replica_attempts"}
            has_ha = ha_columns <= source_columns
            if source_columns & ha_columns and not has_ha:
                raise ValueError("Incomplete HA journal snapshot")
            if has_ha and not ha_columns <= target_columns:
                raise ValueError("Upgrade the live journal before restoring HA peer obligations")
            if db.execute("""SELECT 1 FROM receipts AS live JOIN snapshot.receipts AS saved
                    ON live.id=saved.id WHERE live.tenant!=saved.tenant OR live.route!=saved.route
                    OR live.body!=saved.body LIMIT 1""").fetchone():
                raise ValueError("Receipt identity conflicts with the live journal")
            with db:
                observed = time.time()
                if has_ha:
                    extra = ",accepted_at,replica_due_at,replicated_at,replica_attempts"
                    selected = ",COALESCE(accepted_at,?),replica_due_at,replicated_at,replica_attempts"
                elif ha_columns <= target_columns:
                    extra, selected = ",accepted_at", ",?"
                else:
                    extra, selected = "", ""
                added = db.execute(
                    "INSERT INTO receipts (id,tenant,route,body,due_at" + extra + ") "
                    "SELECT id,tenant,route,body,?" + selected + " FROM snapshot.receipts "
                    "WHERE 1 ON CONFLICT(id) DO NOTHING", (observed, observed) if extra else (observed,),
                ).rowcount
                if ha_columns <= target_columns:
                    stamp = "COALESCE((SELECT saved.accepted_at FROM snapshot.receipts AS saved WHERE saved.id=receipts.id),?)" if has_ha else "?"
                    db.execute("UPDATE receipts SET accepted_at=" + stamp + " WHERE accepted_at IS NULL "
                        "AND id IN (SELECT id FROM snapshot.receipts)", (observed,))
                if has_ha:
                    # An existing local-only row must not erase a promised peer
                    # copy. Preserve live delivery/ack state and never replace a
                    # newer peer acknowledgment with an older pending snapshot.
                    db.execute("""UPDATE receipts SET
                        replica_due_at=COALESCE(replica_due_at,
                            (SELECT saved.replica_due_at FROM snapshot.receipts AS saved WHERE saved.id=receipts.id)),
                        accepted_at=COALESCE(accepted_at,
                            (SELECT saved.accepted_at FROM snapshot.receipts AS saved WHERE saved.id=receipts.id))
                        WHERE replicated_at IS NULL AND replica_due_at IS NULL
                        AND EXISTS (SELECT 1 FROM snapshot.receipts AS saved WHERE saved.id=receipts.id
                            AND saved.replica_due_at IS NOT NULL AND saved.replicated_at IS NULL)""")
    return {"receiptsAdded": added}
