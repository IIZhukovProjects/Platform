"""Bounded native migration task transport, with deterministic durable receipts."""
import hashlib
import json

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import AgentTasks

CAPABILITY = 'observability-site-transfer-v1'


class NativeSiteTransfer:
    def __init__(self, store, check):
        self.agents = AgentTasks(store)
        self.check = check

    def capabilities(self, host):
        self.check()
        client = self.agents.client(host)
        try:
            data = client.request('GET', '/v1/data/capabilities')
            return data.get('features', ()) if data.get('version') == 1 else ()
        finally:
            client.close()

    def task(self, node, action, payload, transfer, generation):
        """One submit/poll only; no worker lease is held sleeping for completion.

        Generation must be above all previous native fences for this instance.
        Stable transfer/action identity recovers a successful task after a crash.
        """
        self.check()
        registry = None
        if action == 'apply':
            from platform_backend.infrastructure.registry import bundle_registry
            registry = bundle_registry(getattr(self.agents.store, 'config', None), payload)
            if registry is not None:
                payload = {**payload, 'registry': registry}
        identity = 'dt_' + hashlib.sha256((transfer + ':' + action + ':' + node.vpsId).encode()).hexdigest()[:48]
        client = self.agents.client(node.vpsId)
        try:
            data = client.request('GET', '/v1/data/capabilities')
            if data.get('version') != 1 or CAPABILITY not in data.get('features', ()):
                raise DomainError('unavailable', 'Upgrade VPS agent for observability site transfer')
            if registry is not None and 'bundle-registry-pull-v1' not in data.get('features', ()):
                raise DomainError('unavailable', 'Upgrade VPS agent for private observability image pulls')
            self.check()
            receipt = client.request('POST', '/v1/data/tasks', {
                'taskId': identity, 'instanceId': node.instanceId,
                'fence': generation * 1000000 + 1, 'action': action,
                'payload': json.dumps(payload),
            })
            if receipt['status'] in ('queued', 'running'):
                return None
            if receipt['status'] != 'succeeded':
                raise DomainError('conflict', 'Observability native task requires recovery: ' + identity)
            result = receipt.get('result')
            if not isinstance(result, dict):
                raise DomainError('conflict', 'Observability native receipt is malformed')
            return result
        finally:
            client.close()

    def relay(self, source, target, snapshot, progress):
        """Replayable bounded chunks; manifest published only after full digest.

        Archives are root-only on the native hosts. Traffic uses the existing
        authenticated agent resolver and its deployment's encrypted transport.
        No plaintext is persisted in the controller or operation metadata.
        """
        digest, size, chunks = hashlib.sha256(), 0, []
        for index, value in enumerate(self.agents.export(source, snapshot['snapshotId'])):
            self.check()
            if len(value) > 4 * 1024 * 1024:
                raise DomainError('conflict', 'Observability archive chunk exceeds limit')
            digest.update(value)
            size += len(value)
            if size > snapshot['size']:
                raise DomainError('conflict', 'Observability archive exceeds native receipt')
            self.agents.upload(target, snapshot['snapshotId'], index, value, restore=True)
            chunks.append({'index': index, 'size': len(value), 'sha256': hashlib.sha256(value).hexdigest()})
        if size != snapshot['size'] or digest.hexdigest() != snapshot['sha256']:
            raise DomainError('conflict', 'Observability archive checksum or size mismatch')
        self.check()
        self.agents.publish(target, snapshot['snapshotId'], chunks, restore=True)
        return {'size': size, 'sha256': digest.hexdigest()}
