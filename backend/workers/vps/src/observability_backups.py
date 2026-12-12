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
from platform_backend.modules.observability.journal_backups import JournalBackups
from platform_backend.modules.observability.recovery_staging import require_journal_maintenance
from platform_backend.modules.observability.repository import ZoneRepository
from platform_backend.modules.vps.service import active_host
from platform_backend.modules.observability.service import allows_host, scoped_job, superseded_scope

logger = logging.getLogger(__name__)
MAX_ARCHIVE = {
    "journal": 2 * 1024**3 + 12 * 1024**2,
    "history": 16 * 1024**3 + 64 * 1024**2,
}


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
    require_journal_maintenance(store, request['zoneId'])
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
    if job['kind'] == 'observability.journal-backup':
        target = SimpleNamespace(vpsId=request['target']['vpsId'], directory=zone_id)
        if not allows_host(store, target.vpsId):
            return superseded_scope(target.vpsId)
        active_host(store, target.vpsId)
    else:
        source_job = backups.backup_job(zone_id, request['backupId'])
        if source_job['status'] != 'succeeded':
            raise DomainError('conflict', 'Journal backup did not complete')
        archived = json.loads(source_job['result'])
        if not allows_host(store, archived['targetVpsId']):
            return superseded_scope(archived['targetVpsId'])
        if archived.get('scope') == 'history' and not request.get('replaceHistory'):
            raise DomainError('conflict', 'Historical restore was not authorized')
        active_host(store, archived['targetVpsId'])
    agents = AgentTasks(store)
    scope = request.get('scope', 'journal') if job['kind'] == 'observability.journal-backup' else archived.get('scope', 'journal')
    # A worker cannot infer a live SQLite format from a historical deployment
    # result. Every receipt snapshot/merge uses the new age-preserving agent;
    # history archives do not include receipt databases.
    needs_v3 = scope == 'journal'
    # Older agents restore a fixed column list and silently lose peer outbox
    # obligations. Reject before snapshot/upload/publish or any data mutation.
    client = agents.client(node.vpsId)
    try:
        capability = client.request('GET', '/v1/data/capabilities')
        if (capability.get('version') != 1 or
                'observability-journal-ha-outbox-v2' not in capability.get('features', ())):
            raise DomainError('unavailable', 'Upgrade the VPS agent to preserve observability peer outbox')
        if needs_v3 and 'observability-journal-virtual-age-v3' not in capability.get('features', ()):
            raise DomainError('unavailable', 'Upgrade the VPS agent to preserve virtual journal acceptance ages')
    finally:
        client.close()
    ident = f"oj_{job['id']}_{job['fence']}"
    if job["kind"] == "observability.journal-backup":
        result = backup(
            agents,
            node,
            context,
            target,
            ident,
            repository,
            zone_id,
            request.get("scope", "journal"),
        )
        if needs_v3:
            result['journalFormat'] = 3
        return result
    return restore(agents, node, context, ident, repository, zone_id, archived)


def backup(agents, node, context, target, ident, repository, zone, scope):
    started = time.time()
    snapshot = agents.call(
        node,
        "snapshot-" + scope,
        {"snapshotId": ident},
        context,
        "snapshot-" + ident,
        feature=(f"observability-{scope}-backup", 'observability-journal-virtual-age-v3')
            if scope == 'journal' else f"observability-{scope}-backup",
    )
    if not 0 < snapshot["size"] <= MAX_ARCHIVE[scope]:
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
    return {
        "artifactId": ident,
        "targetVpsId": target.vpsId,
        "chunks": chunks,
        "sizeBytes": total,
        "snapshotStartedAt": started,
        "scope": scope,
        "sha256": digest.hexdigest(),
    }


def restore(agents, node, context, ident, repository, zone, archived):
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
        feature=(f"observability-{scope}-backup", 'observability-journal-virtual-age-v3')
            if scope == 'journal' else f"observability-{scope}-backup",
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
