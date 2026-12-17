"""Lossless native transfer orchestration; ownership changes are explicit CAS.

A runtime supplies placement-specific bundle rendering and atomic ownership
adoption. This class deliberately never starts the source after a failure.
"""
import hashlib
from platform_backend.common.errors import DomainError

CAPABILITY = 'observability-site-transfer-v1'


def require(value, message):
    if not value:
        raise DomainError('conflict', message)


class ObservabilityMigrationProvider:
    def __init__(self, runtime):
        self.runtime = runtime

    def preflight(self, actor, item, source, target):
        actor.require('observability.zone.manage')
        actor.require('vps.command')
        blockers = list(self.runtime.preflight(item['payload']['zone'], source, target))
        for host in (source, target):
            if CAPABILITY not in self.runtime.capabilities(host['id']):
                blockers.append('Upgrade VPS agent for lossless observability site transfer')
        estimate = getattr(type(self.runtime), 'reservation', None)
        if estimate is not None:
            try:
                item['payload']['reservation'] = estimate(self.runtime, item['payload']['zone'], source['id'])
            except DomainError as exc:
                blockers.append(str(exc))
        if source['id'] == target['id']:
            blockers.append('Observability destination must differ from source')
        return blockers

    def advance(self, actor, item, parent, step):
        actor.require('observability.zone.manage')
        actor.require('vps.command')
        zone = item['payload']['zone']
        source, target = parent['sourceVpsId'], parent['targetVpsId']
        self.runtime.authority(parent, zone, step)
        transfer = 'obs_' + hashlib.sha256((parent['id'] + ':' + item['id']).encode()).hexdigest()[:32]
        phase = step.get('transferPhase', 'stage')
        capacity = getattr(type(self.runtime), 'capacity', None)
        if capacity is not None and phase in ('stage', 'stop', 'snapshot'):
            capacity(self.runtime, zone, parent, item['payload'].get('reservation'))
        if phase == 'stage':
            receipt = self.runtime.stage(zone, source, target, transfer)
            if receipt is None:
                return False
            require(receipt.get('staged') is True, 'Destination staging has no native proof')
            step.update(transferPhase='quiesce', transferId=transfer)
        elif phase == 'quiesce':
            receipt = self.runtime.quiesce(zone, parent, transfer)
            if receipt is None:
                return False
            require(receipt.get('quiesced') is True, 'Observability ingress and background writers are not fenced')
            step.update(quiesceReceipt=receipt['id'], transferPhase='stop')
        elif phase == 'stop':
            receipt = self.runtime.stop(zone, source, transfer)
            if receipt is None:
                return False
            require(receipt.get('stopped') is True, 'Source stop is not proven')
            step['transferPhase'] = 'snapshot'
        elif phase == 'snapshot':
            receipt = self.runtime.snapshot(zone, source, transfer)
            if receipt is None:
                return False
            digest = receipt.get('sha256', '')
            require(receipt.get('snapshotId') == transfer and type(receipt.get('size')) is int
                    and receipt['size'] > 0 and len(digest) == 64
                    and all(c in '0123456789abcdef' for c in digest), 'Invalid snapshot receipt')
            step.update(snapshot={'snapshotId': transfer, 'size': receipt['size'], 'sha256': digest}, transferPhase='relay')
        elif phase == 'relay':
            receipt = self.runtime.relay(zone, source, target, step['snapshot'], step)
            if receipt is None:
                return False
            require(receipt.get('sha256') == step['snapshot']['sha256'] and receipt.get('size') == step['snapshot']['size'],
                    'Archive checksum or size mismatch')
            step['transferPhase'] = 'restore'
        elif phase == 'restore':
            receipt = self.runtime.restore(zone, target, step['snapshot'])
            if receipt is None:
                return False
            require(receipt.get('restored') is True and receipt.get('sha256') == step['snapshot']['sha256'],
                    'Restore is not verified')
            step['transferPhase'] = 'probe'
        elif phase == 'probe':
            receipt = self.runtime.probe(zone, target, transfer)
            if receipt is None:
                return False
            require(receipt.get('ready') is True and receipt.get('ingestionStarted') is False,
                    'Target storage readiness must not start ingestion before adoption')
            step['transferPhase'] = 'adopt'
        elif phase == 'adopt':
            # Runtime CAS is idempotent by transfer ID across a crash between
            # committing placement and checkpointing the parent receipt.
            self.runtime.adopt(zone, parent, transfer, step)
            step['transferPhase'] = 'publish'
        elif phase == 'publish':
            receipt = self.runtime.publish(zone, parent, transfer)
            if receipt is None:
                return False
            require(receipt.get('published') is True, 'Destination routes have not converged')
            step.update(transferPhase='complete', sourceArchiveRetained=True)
        else:
            require(phase == 'complete', 'Unknown observability transfer phase')
        return step['transferPhase'] == 'complete'
