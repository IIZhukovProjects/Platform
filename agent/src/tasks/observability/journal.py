"""Online snapshots of the observability receipt database."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

FILENAME = "receipts.sqlite"
MAX_DATABASE_BYTES = 2 * 1024**3 + 8 * 1024**2


def journal_path(root):
    directory = root / "volume-otlp-journal"
    path = directory / FILENAME
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError("Observability journal is not available")
    return path


SIGNALS = {
    "metrics": ("/v1/metrics", "/prometheus/write"),
    "logs": ("/v1/logs", "/loki/write"),
    "traces": ("/v1/traces",),
}
DIRECTORY = FILENAME + ".signals"
ANCHOR = DIRECTORY + ".active"
CATALOG = DIRECTORY + "/catalog.json"


def _unique(items):
    values = dict(items)
    if len(values) != len(items):
        raise ValueError("Duplicate journal field")
    return values


def _metadata(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        raise ValueError("Incomplete journal metadata")
    return path.read_bytes()


def _connect(path, *, immutable=False):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or invalid journal file")
    uri = path.absolute().as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
    db = sqlite3.connect(uri, uri=True)
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def _layout(base, *, immutable=False, metadata_only=False):
    directory, anchor = base / DIRECTORY, base / ANCHOR
    if not os.path.lexists(directory) and not os.path.lexists(anchor):
        return {}
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Incomplete journal partition set")
    raw = _metadata(base / CATALOG)
    if _metadata(anchor) != (hashlib.sha256(raw).hexdigest() + "\n").encode():
        raise ValueError("Journal catalog digest mismatch")
    data = json.loads(raw, object_pairs_hook=_unique)
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "identities", "limits"}
        or type(data["version"]) is not int
        or data["version"] != 1
    ):
        raise ValueError("Invalid journal catalog")
    limits, ids = data["limits"], data["identities"]
    if (
        not isinstance(limits, dict)
        or limits.keys() != SIGNALS.keys()
        or any(type(n) is not int or n < 8 for n in limits.values())
        or sum(limits.values()) > 2048
        or not isinstance(ids, dict)
        or ids.keys() != SIGNALS.keys()
        or any(
            not isinstance(i, str) or not re.fullmatch("[a-f0-9]{32}", i)
            for i in ids.values()
        )
        or len(set(ids.values())) != len(SIGNALS)
    ):
        raise ValueError("Invalid journal partition set")
    for signal, ident in ids.items():
        leaf = directory / (signal + ".sqlite")
        if leaf.is_symlink() or not leaf.is_file():
            raise ValueError("Missing or invalid journal file")
        if metadata_only:
            continue
        with closing(_connect(leaf, immutable=immutable)) as db:
            if db.execute("SELECT id FROM journal_partition LIMIT 2").fetchall() != [
                (ident,)
            ]:
                raise ValueError("Journal partition identity mismatch")
    return limits


def _files(limits):
    return {
        FILENAME: MAX_DATABASE_BYTES,
        **{
            f"{DIRECTORY}/{signal}.sqlite": (limits[signal] + 8) * 1024**2
            for signal in SIGNALS
            if signal in limits
        },
    }


def journal_files(root):
    base = journal_path(root).parent
    return [base / name for name in _files(_layout(base))]


def guard_journal_apply(root, bundle):
    # Refuse an old or mismatched bundle before it can replace the mounted gateway.
    base = root / "volume-otlp-journal"
    if base.is_symlink():
        raise ValueError("Unsafe journal volume")
    limits = _layout(base)
    if not limits and "OTLP_JOURNAL_SIGNAL_LIMITS" not in bundle.get(
        "compose.json", ""
    ):
        return
    service = json.loads(bundle["compose.json"])["services"]["otlp"]
    environment = service["environment"]
    value = environment.get("OTLP_JOURNAL_SIGNAL_LIMITS")
    requested = json.loads(value, object_pairs_hook=_unique) if value else None
    if (
        not isinstance(requested, dict)
        or requested.keys() != SIGNALS.keys()
        or any(type(n) is not int or n < 8 for n in requested.values())
        or sum(requested.values()) > 2048
    ):
        raise ValueError("Invalid journal partition profile")
    volumes = service["volumes"]
    if not isinstance(volumes, list) or not all(
        isinstance(v, str) and ":" in v for v in volumes
    ):
        raise ValueError("Unsupported journal volume layout")
    bindings = [v for v in volumes if v.split(":")[1].split("/")[1:2] == ["journal"]]
    if environment.get("OTLP_JOURNAL_PATH") != "/journal/" + FILENAME or bindings != [
        "./volume-otlp-journal:/journal"
    ]:
        raise ValueError("Journal path and bind must be preserved")
    if limits:
        journal_path(root)
        if requested != limits:
            raise ValueError("Journal partition profile cannot change during apply")
    else:
        filesystem = os.statvfs(base if base.is_dir() else root)
        needed = (sum(requested.values()) + 3 * (128 + 8) + 512) * 1024**2
        if filesystem.f_bavail * filesystem.f_frsize < needed:
            raise ValueError("Insufficient reserve for journal partition activation")


@contextmanager
def locked_journals(root, *, exclusive):
    base = journal_path(root).parent
    limits = _layout(base)
    if not limits:
        yield base, limits
        return
    with (base / ANCHOR).open("rb") as witness:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(witness.fileno(), mode | fcntl.LOCK_NB)
        if _layout(base) != limits or not os.path.samestat(
            os.fstat(witness.fileno()), (base / ANCHOR).stat()
        ):
            raise ValueError("Journal configuration changed during maintenance")
        yield base, limits


def journal_status(root):
    # Even SQLite mode=ro may create WAL sidecars in a writable directory.
    # This advisory check only inspects the catalog, paths and lifetime lock.
    # The actual merge validates all partition UUIDs under LOCK_EX.
    base = journal_path(root).parent
    limits = _layout(base, metadata_only=True)
    if not limits:
        return {"signalLimitsMiB": None, "offline": False}
    with (base / ANCHOR).open("rb") as witness:
        try:
            fcntl.flock(witness.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            offline = os.path.samestat(
                os.fstat(witness.fileno()), (base / ANCHOR).stat()
            )
        except BlockingIOError:
            offline = False
    return {"signalLimitsMiB": limits, "offline": offline}


def _validate_snapshot(temp, files):
    for name in files:
        if name == FILENAME:
            continue
        with closing(_connect(temp / name, immutable=True)) as db:
            db.execute(
                "ATTACH DATABASE ? AS legacy",
                ((temp / FILENAME).absolute().as_uri() + "?mode=ro&immutable=1",),
            )
            if db.execute(
                "SELECT 1 FROM main.receipts JOIN legacy.receipts USING(id) LIMIT 1"
            ).fetchone():
                raise ValueError("Conflicting journal generations in snapshot")
            routes = SIGNALS[Path(name).stem]
            choices = ",".join("?" for _ in routes)
            if db.execute(
                f"SELECT 1 FROM receipts WHERE route NOT IN ({choices}) LIMIT 1", routes
            ).fetchone():
                raise ValueError("Unexpected route in snapshot partition")


def snapshot_journal(root, archive):
    with locked_journals(root, exclusive=False) as (base, limits):
        _snapshot(base, limits, archive)
        return limits


def _snapshot(base, limits, archive):
    files = _files(limits)
    deadline = time.monotonic() + 180

    def check_deadline(*_):
        if time.monotonic() >= deadline:
            raise TimeoutError("Journal snapshot exceeded its deadline")

    with tempfile.TemporaryDirectory(dir=archive.parent) as directory:
        temp = Path(directory)
        if limits:
            (temp / DIRECTORY).mkdir()
            for item in (CATALOG, ANCHOR):
                (temp / item).write_bytes(_metadata(base / item))
        # Legacy owners may be retired and then reaccepted in a signal lane.
        # Copy that lane first, then verify disjoint ownership before publish.
        for name, maximum in reversed(list(files.items())):
            database = temp / name
            with (
                closing(_connect(base / name)) as live,
                closing(sqlite3.connect(database)) as copy,
            ):
                live.backup(copy, pages=256, progress=check_deadline)
            if not 0 < database.stat().st_size <= maximum:
                raise ValueError("Unexpected journal snapshot size")
        if _layout(temp, immutable=True) != limits or _layout(base) != limits:
            raise ValueError("Journal configuration changed during snapshot")
        _validate_snapshot(temp, files)
        pending = temp / "backup.tar.gz"
        with tarfile.open(pending, "w:gz", compresslevel=3) as output:
            for name in [*files, *([CATALOG, ANCHOR] if limits else [])]:
                output.add(temp / name, arcname=name, recursive=False)
        pending.chmod(0o600)
        with pending.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(pending, archive)


def restore_journal(root, archive):
    base = journal_path(root).parent
    limits = _layout(base)
    files = _files(limits)
    with tempfile.TemporaryDirectory(dir=archive.parent) as directory:
        temp = Path(directory)
        members = dict(files)
        if limits:
            (temp / DIRECTORY).mkdir()
            members.update({CATALOG: 4096, ANCHOR: 65})
        with tarfile.open(archive, "r|gz") as source:
            for name, maximum in members.items():
                member = source.next()
                if (
                    member is None
                    or member.name != name
                    or not member.isfile()
                    or not 0 < member.size <= maximum
                ):
                    raise ValueError("Invalid journal snapshot")
                with (
                    source.extractfile(member) as reader,
                    (temp / name).open("xb") as out,
                ):
                    shutil.copyfileobj(reader, out, length=1024 * 1024)
                if (temp / name).stat().st_size != member.size:
                    raise ValueError("Truncated journal archive")
            if source.next() is not None:
                raise ValueError("Invalid journal archive")
        if _layout(temp, immutable=True) != limits:
            raise ValueError("Restore requires a compatible journal profile")
        # Serialize with live writers. Validate all sources and merge before
        # committing any partition. A retry after a crash is idempotent.
        with ExitStack() as stack:
            if limits:
                # A concurrent append can otherwise cross the legacy lookup and
                # enter a new lane after the restore inserted an old owner.
                try:
                    _, current = stack.enter_context(
                        locked_journals(root, exclusive=True)
                    )
                except BlockingIOError:
                    raise ValueError(
                        "Stop the partitioned gateway before restoring"
                    ) from None
                if current != limits:
                    raise ValueError("Journal configuration changed during restore")
            handles = {}
            for name, maximum in files.items():
                target = (base / name).absolute().as_uri() + "?mode=rw"
                db = stack.enter_context(
                    closing(sqlite3.connect(target, timeout=30, uri=True))
                )
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA synchronous=FULL")
                db.execute(f"PRAGMA max_page_count={maximum // 4096}")
                db.execute(
                    "ATTACH DATABASE ? AS snapshot",
                    ((temp / name).absolute().as_uri() + "?mode=ro&immutable=1",),
                )
                stack.enter_context(db)
                db.execute("BEGIN IMMEDIATE")
                handles[name] = db
            if limits:
                for name, db in handles.items():
                    if name == FILENAME:
                        continue
                    routes = SIGNALS[Path(name).stem]
                    choices = ",".join("?" for _ in routes)
                    if db.execute(
                        f"SELECT 1 FROM snapshot.receipts WHERE route NOT IN ({choices}) LIMIT 1",
                        routes,
                    ).fetchone():
                        raise ValueError("Receipt belongs to another journal partition")
                    for alias, path in (
                        ("old", base / FILENAME),
                        ("saved_old", temp / FILENAME),
                    ):
                        uri = (
                            path.absolute().as_uri()
                            + "?mode=ro"
                            + ("&immutable=1" if alias == "saved_old" else "")
                        )
                        db.execute(f"ATTACH DATABASE ? AS {alias}", (uri,))
                    for left, right in (
                        ("snapshot", "old"),
                        ("snapshot", "saved_old"),
                        ("main", "saved_old"),
                    ):
                        if db.execute(
                            f"SELECT 1 FROM {left}.receipts JOIN {right}.receipts USING(id) LIMIT 1"
                        ).fetchone():
                            raise ValueError(
                                "Receipt belongs to another journal generation"
                            )
            added = sum(_merge(db) for db in handles.values())
    return {"receiptsAdded": added}


def _merge(db):
    source_columns = {
        row[1] for row in db.execute("PRAGMA snapshot.table_info(receipts)")
    }
    target_columns = {row[1] for row in db.execute("PRAGMA main.table_info(receipts)")}
    ha_columns = {"accepted_at", "replica_due_at", "replicated_at", "replica_attempts"}
    has_ha = ha_columns <= source_columns
    source_age_v3 = "legacy_observed_at" in source_columns
    target_age_v3 = "legacy_observed_at" in target_columns
    if source_columns & ha_columns and not has_ha:
        raise ValueError("Incomplete HA journal snapshot")
    if has_ha and not ha_columns <= target_columns:
        raise ValueError(
            "Upgrade the live journal before restoring HA peer obligations"
        )
    if source_age_v3 and (not has_ha or not target_age_v3):
        raise ValueError(
            "Upgrade the live journal before restoring virtual acceptance ages"
        )
    if db.execute("""SELECT 1 FROM receipts AS live JOIN snapshot.receipts AS saved
            ON live.id=saved.id WHERE live.tenant!=saved.tenant OR live.route!=saved.route
            OR live.body!=saved.body LIMIT 1""").fetchone():
        raise ValueError("Receipt identity conflicts with the live journal")
    observed = time.time()
    source_age = (
        (
            "COALESCE(saved.accepted_at,saved.legacy_observed_at)"
            if source_age_v3
            else "saved.accepted_at"
        )
        if has_ha
        else "NULL"
    )
    saved_age = (
        "(SELECT "
        + source_age
        + " FROM snapshot.receipts AS saved WHERE saved.id=receipts.id)"
    )
    effective_age = (
        "MIN(COALESCE("
        + saved_age
        + ",:observed),COALESCE(legacy_observed_at,:observed))"
        if target_age_v3
        else "COALESCE(" + saved_age + ",:observed)"
    )
    if has_ha:
        extra = ",accepted_at,replica_due_at,replicated_at,replica_attempts"
        selected = (
            ",COALESCE(accepted_at,"
            + ("legacy_observed_at," if source_age_v3 else "")
            + ":observed),replica_due_at,replicated_at,replica_attempts"
        )
    elif ha_columns <= target_columns:
        extra, selected = ",accepted_at", ",:observed"
    else:
        extra, selected = "", ""
    added = db.execute(
        "INSERT INTO receipts (id,tenant,route,body,due_at" + extra + ") "
        "SELECT id,tenant,route,body,:observed" + selected + " FROM snapshot.receipts "
        "WHERE 1 ON CONFLICT(id) DO NOTHING",
        {"observed": observed},
    ).rowcount
    if ha_columns <= target_columns:
        # A v3 live NULL already has a durable virtual age. Only an
        # earlier imported age warrants rewriting that existing row.
        older = (
            " AND "
            + effective_age
            + " < COALESCE(legacy_observed_at,1.7976931348623157e308)"
            if target_age_v3
            else ""
        )
        db.execute(
            "UPDATE receipts SET accepted_at="
            + effective_age
            + " WHERE accepted_at IS NULL "
            "AND id IN (SELECT id FROM snapshot.receipts)" + older,
            {"observed": observed},
        )
    if has_ha:
        # An existing local-only row must not erase a promised peer
        # copy. Preserve live delivery/ack state and never replace a
        # newer peer acknowledgment with an older pending snapshot.
        db.execute(
            """UPDATE receipts SET
            replica_due_at=COALESCE(replica_due_at,
                (SELECT saved.replica_due_at FROM snapshot.receipts AS saved WHERE saved.id=receipts.id)),
            accepted_at=COALESCE(accepted_at,"""
            + effective_age
            + """)
            WHERE replicated_at IS NULL AND replica_due_at IS NULL
            AND EXISTS (SELECT 1 FROM snapshot.receipts AS saved WHERE saved.id=receipts.id
                AND saved.replica_due_at IS NOT NULL AND saved.replicated_at IS NULL)""",
            {"observed": observed},
        )
    return added
