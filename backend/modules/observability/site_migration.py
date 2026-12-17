"""Lossless native transfer orchestration; ownership changes are explicit CAS.

A runtime supplies placement-specific bundle rendering and atomic ownership
adoption. This class deliberately never starts the source after a failure.
"""
import hashlib
import re
from platform_backend.common.errors import DomainError

CAPABILITY = 'observability-site-transfer-v1'


def require(value, message):
    if not value:
        raise DomainError('conflict', message)


class ObservabilityMigrationProvider:
    def __init__(self, runtime):
        self.runtime = runtime

    def preflight(self, actor, item, source, target):
        fork = getattr(type(self.runtime), 'fork', None)
        runtime = fork(self.runtime) if fork is not None else self.runtime
        actor.require('observability.zone.manage')
        actor.require('vps.command')
        runtime.retire_collector_first = item['payload'].get('retireCollectorFirst') is True
        blockers = list(runtime.preflight(item['payload']['zone'], source, target))
        for host in (source, target):
            if CAPABILITY not in runtime.capabilities(host['id']):
                blockers.append('Upgrade VPS agent for lossless observability site transfer')
        if 'observability-source-retirement-v1' not in runtime.capabilities(source['id']):
            blockers.append('Upgrade source VPS agent for exact stopped-container retirement')
        for hook in ('image_plan', 'collector_plan', 'dns_plan', 'consumer_plan'):
            method = getattr(type(runtime), hook, None)
            if method is not None:
                try:
                    item['payload'].update(method(runtime, item['payload']['zone'], source['id'], target['id']))
                except DomainError as exc:
                    blockers.append(str(exc))
        publications = getattr(type(runtime), 'publications', None)
        if publications is not None:
            try:
                item['payload']['publications'] = publications(runtime, item['payload']['zone'], source['id'])
                if item['payload']['publications']:
                    actor.require('traffic.read')
                    actor.require('traffic.manage')
            except DomainError as exc:
                blockers.append(str(exc))
        policy = getattr(type(runtime), 'policy_proof', None)
        if policy is not None:
            try:
                item['payload']['policyProof'] = policy(runtime, item['payload']['zone'], source['id'], target['id'])
            except DomainError as exc:
                blockers.append(str(exc))
        estimate = getattr(type(runtime), 'reservation', None)
        if estimate is not None:
            try:
                item['payload']['reservation'] = estimate(runtime, item['payload']['zone'], source['id'])
                extra = item['payload'].get('targetCollectorConsolidation')
                if extra:
                    item['payload']['reservation']['disk'] += extra['archiveDiskBudget']
            except DomainError as exc:
                blockers.append(str(exc))
        if source['id'] == target['id']:
            blockers.append('Observability destination must differ from source')
        return blockers

    def advance(self, actor, item, parent, step):
        fork = getattr(type(self.runtime), 'fork', None)
        runtime = fork(self.runtime) if fork is not None else self.runtime
        actor.require('observability.zone.manage')
        actor.require('vps.command')
        zone = item['payload']['zone']
        runtime.retire_collector_first = item['payload'].get('retireCollectorFirst') is True
        source, target = parent['sourceVpsId'], parent['targetVpsId']
        configure = getattr(type(runtime), 'configure_migration', None)
        if configure is not None:
            configure(runtime, item, parent, step)
        runtime.actor = actor
        runtime.expected_publications = item['payload'].get('publications', [])
        runtime.expected_policy_proof = item['payload'].get('policyProof')
        runtime.authority(parent, zone, step)
        transfer = 'obs_' + hashlib.sha256((parent['id'] + ':' + item['id']).encode()).hexdigest()[:32]
        phase = step.get('transferPhase', 'stage')
        capacity = getattr(type(runtime), 'capacity', None)
        if capacity is not None and phase in ('stage', 'stop', 'snapshot'):
            capacity(runtime, zone, parent, item['payload'].get('reservation'))
        if phase == 'stage':
            receipt = runtime.stage(zone, source, target, transfer)
            if receipt is None:
                return False
            require(receipt.get('staged') is True, 'Destination staging has no native proof')
            step.update(transferPhase='source-collector' if item['payload'].get('sourceEmbeddedCollectorReplay') else 'quiesce', transferId=transfer)
        elif phase == 'source-collector':
            if runtime.drain_source_collector(zone, parent, step, transfer):
                step['transferPhase'] = 'quiesce'
        elif phase == 'quiesce':
            receipt = runtime.quiesce(zone, parent, transfer)
            if receipt is None:
                return False
            require(receipt.get('quiesced') is True, 'Observability ingress and background writers are not fenced')
            step.update(quiesceReceipt=receipt['id'], transferPhase='stop')
        elif phase == 'stop':
            receipt = runtime.stop(zone, source, transfer)
            if receipt is None:
                return False
            require(receipt.get('stopped') is True, 'Source stop is not proven')
            step['transferPhase'] = 'engines' if item['payload'].get('sourceProofs') else 'snapshot'
        elif phase == 'engines':
            if runtime.transfer_engines(zone, parent, step, transfer):
                step['transferPhase'] = 'snapshot'
        elif phase == 'snapshot':
            receipt = runtime.snapshot(zone, source, transfer)
            if receipt is None:
                return False
            digest = receipt.get('sha256', '')
            require(receipt.get('snapshotId') == transfer and type(receipt.get('size')) is int
                    and receipt['size'] > 0 and len(digest) == 64
                    and all(c in '0123456789abcdef' for c in digest), 'Invalid snapshot receipt')
            require(isinstance(receipt.get('sourceInstanceId'), str) and bool(receipt['sourceInstanceId']) and isinstance(receipt.get('sourceContainers'), list) and 1 <= len(receipt['sourceContainers']) <= 16, 'Source container ownership proof is missing')
            require(all(isinstance(row, dict) and set(row) == {'id', 'image'} and isinstance(row['id'], str) and re.fullmatch(r'[a-f0-9]{64}', row['id']) and isinstance(row['image'], str) and re.fullmatch(r'sha256:[a-f0-9]{64}', row['image']) for row in receipt['sourceContainers']), 'Source container ownership proof is malformed')
            require(len({row['id'] for row in receipt['sourceContainers']}) == len(receipt['sourceContainers']), 'Duplicate source container proof')
            step.update(snapshot={key: receipt[key] for key in ('snapshotId', 'size', 'sha256', 'sourceInstanceId', 'sourceContainers')}, transferPhase='relay')
        elif phase == 'relay':
            receipt = runtime.relay(zone, source, target, step['snapshot'], step)
            if receipt is None:
                return False
            require(receipt.get('sha256') == step['snapshot']['sha256'] and receipt.get('size') == step['snapshot']['size'],
                    'Archive checksum or size mismatch')
            step['transferPhase'] = 'restore'
        elif phase == 'restore':
            receipt = runtime.restore(zone, target, step['snapshot'])
            if receipt is None:
                return False
            require(receipt.get('restored') is True and receipt.get('sha256') == step['snapshot']['sha256'],
                    'Restore is not verified')
            step['transferPhase'] = 'probe'
        elif phase == 'probe':
            receipt = runtime.probe(zone, target, transfer)
            if receipt is None:
                return False
            require(receipt.get('ready') is True and receipt.get('ingestionStarted') is False,
                    'Target storage readiness must not start ingestion before adoption')
            step['transferPhase'] = 'adopt'
        elif phase == 'adopt':
            # Runtime CAS is idempotent by transfer ID across a crash between
            # committing placement and checkpointing the parent receipt.
            runtime.adopt(zone, parent, transfer, step)
            step['transferPhase'] = 'publish'
        elif phase == 'publish':
            receipt = runtime.publish(zone, parent, transfer)
            if receipt is None:
                return False
            require(receipt.get('published') is True, 'Destination routes have not converged')
            step.update(transferPhase='retire-source', sourceArchiveRetained=True)
        elif phase == 'retire-source':
            receipt = runtime.retire_source(zone, parent, transfer, step['snapshot'])
            if receipt is None:
                return False
            require(receipt.get('retired') is True, 'Exact stopped source containers have not been retired')
            finish = getattr(type(runtime), 'finish_migration', None)
            if finish is not None:
                finish(runtime, zone, parent, step)
            step.update(transferPhase='complete', sourceContainersRetired=True)
        else:
            require(phase == 'complete', 'Unknown observability transfer phase')
        return step['transferPhase'] == 'complete'
