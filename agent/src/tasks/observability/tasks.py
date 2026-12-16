"""Observability history and journal task handlers."""

from ..validation import safe


def history(runtime, root, action, payload):
    from .history import restore_history, snapshot_history

    snapshot_id = safe(payload["snapshotId"])
    archive = runtime.root / "exports" / (snapshot_id + ".tar.gz")
    archive.parent.mkdir(exist_ok=True, mode=0o700)
    if action == "snapshot-history":
        snapshot_history(root, archive, runtime.compose)
        return runtime.export_info(archive, snapshot_id)
    return restore_history(
        root, archive, snapshot_id, float(payload["capturedAt"]), runtime.compose
    )


def journal_status(runtime, root, action, payload):
    from .journal import journal_status

    return journal_status(root)


def journal_snapshot(runtime, root, action, payload):
    from .journal import restore_journal, snapshot_journal

    snapshot_id = safe(payload["snapshotId"])
    archive = runtime.root / "exports" / (snapshot_id + ".tar.gz")
    archive.parent.mkdir(exist_ok=True, mode=0o700)
    if action == "snapshot-journal":
        if not archive.exists():
            limits = snapshot_journal(root, archive)
        else:
            from .journal import journal_status

            limits = journal_status(root)["signalLimitsMiB"]
            if limits:
                raise ValueError("A partitioned snapshot requires a new snapshot ID")
        result = runtime.export_info(archive, snapshot_id)
        if limits:
            result["signalLimitsMiB"] = limits
        return result
    return restore_journal(root, archive)
