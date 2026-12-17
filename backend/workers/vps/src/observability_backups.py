"""Stream an authenticated journal snapshot to a third VPS and replay it on demand."""

import hashlib
import hmac
import json
import logging
import os
import time
from types import SimpleNamespace

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from httpx import HTTPError

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.infrastructure.execution import checkpoint
from platform_backend.infrastructure.vps.client import AgentHTTPError
from platform_backend.modules.observability import otlp_journal
from platform_backend.modules.observability.journal_backups import JournalBackups
from platform_backend.modules.observability.recovery_staging import (
    require_journal_maintenance,
)
from platform_backend.modules.observability.repository import ZoneRepository
from platform_backend.modules.observability.service import (
    allows_host,
    scoped_job,
    superseded_scope,
)
from platform_backend.modules.vps.service import active_host

from .observability_bundle import journal_policy

logger = logging.getLogger(__name__)
MIB = 1024**2
SPLIT_JOURNAL = "otlp-signal-journals-v1"
JOURNAL_AGE = "observability-journal-virtual-age-v3"
JOURNAL_OUTBOX = "observability-journal-ha-outbox-v2"
MAX_ARCHIVE = {
    "journal": 2 * 1024**3 + 12 * MIB,
    "history": 16 * 1024**3 + 64 * MIB,
}


def journal_limits(value):
    if value is not None:
        try:
            return otlp_journal.validate_signal_limits(value)
        except ValueError:
            raise DomainError(
                "conflict", "Invalid observability journal partition profile"
            ) from None
    return None


def applied_limits(store, repository, record):
    result = repository.applied_result(record, store.get_job(record["job_id"]))
    limits = journal_limits(result.get("signalLimitsMiB"))
    try:
        configured = journal_policy(
            store.state_dir, record["zone_id"], record["site"], record["host_id"]
        )
    except (OSError, ValueError, RecursionError):
        raise DomainError(
            "conflict", "Invalid observability journal placement policy"
        ) from None
    if configured is not None and configured != limits:
        raise DomainError(
            "conflict",
            "The configured signal journal profile does not match the applied deployment",
        )
    return limits


def archive_limit(scope, limits):
    if scope == "journal" and limits is not None:
        # Each of the three lane DBs reserves 8 MiB beyond the configured
        # page limit. Keep a separate allowance for tar/gzip and the catalog.
        return MAX_ARCHIVE[scope] + (sum(limits.values()) + 32) * MIB
    return MAX_ARCHIVE[scope]


def snapshot_features(scope, limits):
    features = (f"observability-{scope}-backup",)
    if scope == "journal":
        features += (JOURNAL_AGE,)
    if limits is not None:
        features += (SPLIT_JOURNAL,)
    return features if len(features) > 1 else features[0]


def check_restore_archive(archived, scope, limits):
    if scope == "journal":
        version = archived.get("journalFormat")
        saved = journal_limits(archived.get("signalLimitsMiB"))
        if (
            (version is not None and type(version) is not int)
            or version not in (None, 1, 2, 3, 4)
            or (version == 4) != (limits is not None)
            or saved != limits
        ):
            raise DomainError(
                "conflict",
                "Journal backup and target must have the same partition profile",
            )
    size = archived.get("sizeBytes")
    if type(size) is not int or not 0 < size <= archive_limit(scope, limits):
        raise DomainError("unavailable", "Journal archive exceeds size limit")


def require_offline_journal(agents, node, context, ident, limits):
    status = agents.call(
        node, "journal-status", {}, context, "status-" + ident, feature=SPLIT_JOURNAL
    )
    if (
        not isinstance(status, dict)
        or journal_limits(status.get("signalLimitsMiB")) != limits
    ):
        raise DomainError(
            "conflict",
            "Native journal partition profile differs from the restore target",
        )
    if status.get("offline") is not True:
        raise DomainError(
            "conflict",
            "Stop the partitioned observability gateway before restoring its journal backup",
        )


def chunk_info(index, data):
    return {
        "index": index,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def encryption(repository, zone, artifact):
    key = bytes.fromhex(repository.signing_key(zone))
    return AESGCM(
        hmac.digest(key, ("observability-backup:" + artifact).encode(), "sha256")
    )


@scoped_job
def prune_journal_backup(store, job):
    request = json.loads(job["input"])
    require_journal_maintenance(store, request["zoneId"])
    active_host(store, job["host_id"])
    target = SimpleNamespace(vpsId=job["host_id"], directory=request["zoneId"])
    checkpoint()
    AgentTasks(store).remove(target, request["artifactId"])
    return {"removed": True}


@scoped_job
def run_journal_job(store, job):
    request = json.loads(job["input"])
    zone_id = request["zoneId"]
    require_journal_maintenance(store, zone_id)
    repository = ZoneRepository(store)
    backups = JournalBackups(repository)
    _, record = backups.site(zone_id, request["site"])
    host, _ = active_host(store, job["host_id"])
    if record["host_id"] != host["id"] or record["mesh_ip"] != host["mesh_ip"]:
        raise DomainError("conflict", "Observability placement changed")
    node = SimpleNamespace(
        instanceId=f"{zone_id}-{request['site']}", vpsId=record["host_id"]
    )
    # A maintenance task runs only after deployment for this generation succeeds.
    context = SimpleNamespace(
        job={**job, "generation": record["generation"], "fence": 999999},
        check=checkpoint,
    )
    # Validate both artifact endpoints before even a capability RPC. A queued
    # pre-rollout backup or restore must not reach a foreign host indirectly.
    backing_up = job["kind"] == "observability.journal-backup"
    if backing_up:
        target = SimpleNamespace(vpsId=request["target"]["vpsId"], directory=zone_id)
        if not allows_host(store, target.vpsId):
            return superseded_scope(target.vpsId)
        active_host(store, target.vpsId)
    else:
        source_job = backups.backup_job(zone_id, request["backupId"])
        if source_job["status"] != "succeeded":
            raise DomainError("conflict", "Journal backup did not complete")
        archived = json.loads(source_job["result"])
        if not allows_host(store, archived["targetVpsId"]):
            return superseded_scope(archived["targetVpsId"])
        if archived.get("scope") == "history" and not request.get("replaceHistory"):
            raise DomainError("conflict", "Historical restore was not authorized")
        active_host(store, archived["targetVpsId"])
    agents = AgentTasks(store)
    scope = (request if backing_up else archived).get("scope", "journal")
    if scope not in MAX_ARCHIVE:
        raise DomainError("invalid_input", "Unsupported observability archive scope")
    limits = applied_limits(store, repository, record)
    if not backing_up:
        check_restore_archive(archived, scope, limits)
    # Older agents restore a fixed column list and silently lose peer outbox
    # obligations. Reject before snapshot/upload/publish or any data mutation.
    client = agents.client(node.vpsId)
    try:
        capability = client.request("GET", "/v1/data/capabilities")
        features = capability.get("features", ())
        if capability.get("version") != 1 or JOURNAL_OUTBOX not in features:
            raise DomainError(
                "unavailable",
                "Upgrade the VPS agent to preserve observability peer outbox",
            )
        if scope == "journal" and JOURNAL_AGE not in features:
            raise DomainError(
                "unavailable",
                "Upgrade the VPS agent to preserve virtual journal acceptance ages",
            )
        if limits is not None and SPLIT_JOURNAL not in features:
            raise DomainError(
                "unavailable",
                "Upgrade the VPS agent to preserve the signal journal partitions",
            )
    finally:
        client.close()
    ident = f"oj_{job['id']}_{job['fence']}"
    if backing_up:
        return backup(
            agents,
            node,
            context,
            target,
            ident,
            repository,
            zone_id,
            scope,
            limits=limits,
        )
    if scope == "journal" and limits is not None:
        require_offline_journal(agents, node, context, ident, limits)
    return restore(
        agents, node, context, ident, repository, zone_id, archived, limits=limits
    )


def backup(
    agents, node, context, target, ident, repository, zone, scope, *, limits=None
):
    started = time.time()
    snapshot = agents.call(
        node,
        "snapshot-" + scope,
        {"snapshotId": ident},
        context,
        "snapshot-" + ident,
        feature=snapshot_features(scope, limits),
    )
    if scope == "journal" and journal_limits(snapshot.get("signalLimitsMiB")) != limits:
        raise DomainError(
            "conflict",
            "Snapshot journal partition profile differs from the applied deployment",
        )
    if type(snapshot.get("size")) is not int or not 0 < snapshot[
        "size"
    ] <= archive_limit(scope, limits):
        raise DomainError("unavailable", "Journal archive exceeds size limit")
    cipher = encryption(repository, zone, ident)
    digest, total, chunks = hashlib.sha256(), 0, []
    for index, block in enumerate(agents.export(node, ident)):
        checkpoint()
        total += len(block)
        if total > snapshot["size"]:
            raise DomainError("unavailable", "Journal archive size changed")
        digest.update(block)
        nonce = os.urandom(12)
        encrypted = nonce + cipher.encrypt(nonce, block, f"{ident}:{index}".encode())
        agents.upload(target, ident, index, encrypted)
        chunks.append(chunk_info(index, encrypted))
    if total != snapshot["size"] or digest.hexdigest() != snapshot["sha256"]:
        raise DomainError("unavailable", "Journal archive checksum mismatch")
    checkpoint()
    agents.publish(target, ident, chunks)
    discard_export(agents, node, context, ident)
    result = {
        "artifactId": ident,
        "targetVpsId": target.vpsId,
        "chunks": chunks,
        "sizeBytes": total,
        "snapshotStartedAt": started,
        "scope": scope,
        "sha256": digest.hexdigest(),
    }
    if scope == "journal":
        result["journalFormat"] = 4 if limits is not None else 3
        if limits is not None:
            result["signalLimitsMiB"] = limits
    return result


def restore(agents, node, context, ident, repository, zone, archived, *, limits=None):
    source = SimpleNamespace(vpsId=archived["targetVpsId"], directory=zone)
    target = SimpleNamespace(vpsId=node.vpsId)
    artifact = archived["artifactId"]
    cipher = encryption(repository, zone, artifact)
    digest, total, chunks = hashlib.sha256(), 0, []
    for index, entry in enumerate(archived["chunks"]):
        checkpoint()
        encrypted = agents.read(source, artifact, index)
        if chunk_info(index, encrypted) != entry:
            raise DomainError("unavailable", "Journal backup chunk checksum mismatch")
        block = cipher.decrypt(
            encrypted[:12], encrypted[12:], f"{artifact}:{index}".encode()
        )
        total += len(block)
        if total > archived["sizeBytes"]:
            raise DomainError("unavailable", "Journal backup size changed")
        digest.update(block)
        agents.upload(target, ident, index, block, restore=True)
        chunks.append(chunk_info(index, block))
    if total != archived["sizeBytes"] or digest.hexdigest() != archived["sha256"]:
        raise DomainError("unavailable", "Journal backup checksum mismatch")
    checkpoint()
    agents.publish(target, ident, chunks, restore=True)
    scope = archived.get("scope", "journal")
    payload = {"snapshotId": ident}
    if scope == "history":
        payload["capturedAt"] = archived["snapshotStartedAt"]
    result = agents.call(
        node,
        "restore-" + scope,
        payload,
        context,
        "restore-" + ident,
        feature=snapshot_features(scope, limits),
    )
    discard_export(agents, node, context, ident)
    return result


def discard_export(agents, node, context, ident):
    try:
        agents.call(
            node, "remove-snapshot", {"snapshotId": ident}, context, "remove-" + ident
        )
    except (AgentHTTPError, DomainError, HTTPError, ValueError):
        logger.warning("Could not remove temporary observability export")
