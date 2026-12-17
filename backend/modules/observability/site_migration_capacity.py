"""Private resource reservations; never infer empty source storage from no data."""
import math
from platform_backend.common.errors import DomainError
from platform_backend.modules.delivery.planning import available
from platform_backend.infrastructure.data.agent import AgentTasks


def reservation(store, node):
    client = AgentTasks(store).client(node.vpsId)
    try:
        features = client.request('GET', '/v1/data/capabilities').get('features', ())
        if 'observability-footprint-v1' not in features:
            raise DomainError('unavailable', 'Upgrade VPS agent for observability resource estimates')
        value = client.request('GET', '/v1/data/instances/' + node.instanceId + '/observability-footprint')
    except DomainError:
        raise
    except Exception:
        raise DomainError('unavailable', 'Observability native resource or fence proof is unavailable') from None
    finally:
        client.close()
    require_new_fence(value.get('currentFence'), None)
    for key in ('cpu', 'memory', 'disk', 'dataBytes'):
        n = value.get(key)
        if type(n) not in (int, float) or not math.isfinite(n) or n < 0 or (key != 'dataBytes' and not n):
            raise DomainError('conflict', 'Invalid observability resource estimate')
    if any(type(value[k]) is not int for k in ('memory', 'disk', 'dataBytes')):
        raise DomainError('conflict', 'Invalid observability byte estimate')
    if type(value.get('entries')) is not int or value['entries'] < 0:
        raise DomainError('conflict', 'Missing observability storage entry count')
    from .site_migration_images import validate
    image_proof = validate(value.get('imageProof'))
    return {'currentFence': value['currentFence'], **{k: value[k] for k in ('cpu', 'memory', 'disk', 'dataBytes')}, 'entries': value['entries'], 'replaySupported': value.get('collectorReplaySupported') is True, 'running': value.get('running') is True, 'embeddedReplaySupported': value.get('embeddedCollectorReplaySupported') is True, 'embeddedCollectorPresent': value.get('embeddedCollectorPresent') is True, 'imageProof': image_proof}


def check_capacity(store, target, required):
    free = available(store.host(target), ())
    if any(required[key] > getattr(free, key) for key in ('cpu', 'memory', 'disk')):
        raise DomainError('conflict', 'Destination has insufficient fresh observability capacity')


def require_new_fence(current, generation):
    if type(current) is not int or not 0 <= current < 2**63:
        raise DomainError('unavailable', 'Upgrade agent for an explicit current observability fence')
    if generation is not None and (type(generation) is not int or generation < 1 or generation * 1000000 + 1 <= current or generation * 1000000 + 1 >= 2**63):
        raise DomainError('conflict', 'Native observability fence requires explicit controller floor reconciliation before migration')


def target_fence(store, node, generation):
    client = AgentTasks(store).client(node.vpsId)
    try:
        value = client.request('GET', '/v1/data/instances/' + node.instanceId + '/observability-fence')
    except Exception:
        raise DomainError('unavailable', 'Destination observability fence proof is unavailable; upgrade or inspect agent') from None
    finally:
        client.close()
    require_new_fence(value.get('currentFence'), generation)
    if value.get('installed') is not False:
        raise DomainError('conflict', 'Destination already has the logical observability root; retain and reconcile it before migration')
    return value['currentFence']
