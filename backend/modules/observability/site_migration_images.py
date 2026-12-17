"""Private source engine proofs and parent-authorized config-only pinning."""
import json
import re
from sqlalchemy import select
from platform_backend.common.errors import DomainError


def validate(proof):
    if not isinstance(proof, dict) or not isinstance(proof.get('services'), dict) or not proof['services'] or len(proof['services']) > 16:
        raise DomainError('conflict', 'Immutable observability engine proof is missing')
    if any(not isinstance(k, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', k) or not isinstance(v, str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', v) for k, v in proof['services'].items()):
        raise DomainError('conflict', 'Invalid observability engine identities')
    if (type(proof.get('imageBytes')) is not int or proof['imageBytes'] <= 0
            or type(proof.get('archiveMaxBytes')) is not int or not proof['imageBytes'] <= proof['archiveMaxBytes'] < 2**63):
        raise DomainError('conflict', 'Immutable observability image staging bound is missing')
    return proof


def pin(bundle, proof):
    proof = validate(proof)
    files = dict(bundle['files'])
    compose = json.loads(files['compose.json'])
    refs = {name: service['image'] for name, service in compose['services'].items()}
    for name, service in compose['services'].items():
        if name not in proof['services']:
            raise DomainError('conflict', 'New observability service requires a source engine proof')
        service.update(image=proof['services'][name], pull_policy='never')
    files['compose.json'] = json.dumps(compose)
    return {**bundle, 'files': files, 'migrationImageProof': {'services': proof['services'], 'renderedRefs': refs}}


def owned_proof(store, job, zone_id, site):
    """The worker restores trusted migration_scope before this call."""
    from importlib.util import find_spec
    name = 'platform_backend.modules.vps.migration_authority'
    if find_spec(name) is None:
        return None
    from platform_backend.modules.vps.migration_authority import current_migration, require_parent
    from platform_backend.modules.vps import migration_state
    identity = current_migration()
    if identity is None:
        return None
    with store.engine.connect() as c:
        row = c.execute(select(migration_state.operations).where(migration_state.operations.c.id == identity)).mappings().first()
        if row is None:
            raise DomainError('conflict', 'Observability migration parent is missing')
        plan = require_parent(c, identity, row['source'], row['target'])
        for item in plan['items']:
            if item['kind'] != 'observability' or item['payload']['zone']['id'] != zone_id:
                continue
            payload = item['payload']
            moved = payload.get('sourceProofs', {})
            if moved.get('site') == site and job['host_id'] == row['target']:
                return validate(moved['imageProof'])
            for peer in payload.get('collectorProofs', []):
                if peer['vpsId'] == job['host_id'] and peer['kind'] == job['kind']:
                    return {**validate(peer['imageProof']), 'nativeGeneration': peer['nativeGeneration']}
            for peer in payload.get('peerProofs', []):
                if peer['site'] == site and peer['vpsId'] == job['host_id']:
                    host = store.host(job['host_id'])
                    if host is None or host['status'] != 'ready' or host['mesh_ip'] != peer['meshIp']:
                        raise DomainError('revision_mismatch', 'Approved observability peer changed')
                    return validate(peer['imageProof'])
    raise DomainError('forbidden', 'Observability image grant is outside the approved migration')


def advance(runtime, zone, parent, step, transfer, proof):
    proof = validate(proof)
    source = runtime.node(zone, parent['sourceVpsId'])
    target = runtime.node(zone, parent['targetVpsId'])
    native = runtime.transport if hasattr(runtime, 'transport') else runtime.native
    generation = runtime.generation(zone) if hasattr(runtime, 'generation') else runtime.expected.generation + 1
    state = step.setdefault('engineTransfer', {'phase': 'export'})
    snapshot = transfer + '_images'
    if state['phase'] == 'export':
        receipt = native.task(source, 'export-observability-images', {'snapshotId': snapshot,
            'expectedImages': proof['services'], 'maxBytes': proof['archiveMaxBytes']}, snapshot, generation)
        if receipt is None:
            return False
        if receipt.get('snapshotId') != snapshot or not receipt.get('size') or not receipt.get('sha256'):
            raise DomainError('conflict', 'Immutable observability engine archive is not proven')
        state.update(archive=receipt, phase='relay')
    elif state['phase'] == 'relay':
        receipt = native.relay(source, target, state['archive'], state)
        if receipt is None:
            return False
        state.update(phase='load', targetArchiveRetained=True)
    elif state['phase'] == 'load':
        receipt = native.task(target, 'import-observability-images', {'snapshotId': snapshot,
            'expectedImages': proof['services'], 'maxBytes': proof['archiveMaxBytes'], 'sha256': state['archive']['sha256']}, snapshot, generation)
        if receipt is None:
            return False
        if receipt.get('loaded') is not True or receipt.get('images') != proof['services']:
            raise DomainError('conflict', 'Preserved observability engines are not loaded')
        state.update(phase='complete', sourceArchiveRetained=True)
    elif state['phase'] != 'complete':
        raise DomainError('conflict', 'Unknown observability engine transfer phase')
    return state['phase'] == 'complete'


def host_bundle(store, job, zone_id, bundle):
    proof = owned_proof(store, job, zone_id, None)
    return {**pin(bundle, proof), '_nativeGeneration': proof['nativeGeneration']} if proof is not None else bundle
