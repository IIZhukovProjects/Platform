"""Validate the bounded agent snapshot and assign authoritative resource labels."""

import base64
import math
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

PROTOCOL = 'host-metrics-v1'
MAX_PAYLOAD = 256 * 1024
METRICS = {
    'system.cpu.time': ('sum', {'cpu', 'state'}),
    'system.memory.usage': ('gauge', {'state'}),
    'system.memory.available': ('gauge', set()),
    'system.filesystem.usage': ('gauge', {'mountpoint', 'state'}),
    **{f'system.cpu.load_average.{minutes}m': ('gauge', set()) for minutes in (1, 5, 15)},
    **{f'system.network.{kind}': ('sum', {'device', 'direction'})
       for kind in ('io', 'errors', 'dropped')},
}


def host_payload(sample, host, identity, now):
    if (sample.get('protocol') != PROTOCOL or sample.get('identity') != identity
            or sample.get('_transport', {}).get('mode') != 'icmp-control'):
        raise ValueError('Host metrics require the enrolled identity and assigned ICMP route')
    observed = sample.get('observedAt')
    if type(observed) not in (float, int) or not now - 60 <= observed <= now + 5:
        raise ValueError('Host metrics snapshot is stale')
    encoded = sample.get('payload')
    if not isinstance(encoded, str) or len(encoded) > MAX_PAYLOAD * 4 // 3 + 4:
        raise ValueError('Host metrics exceed payload bound')
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) > MAX_PAYLOAD:
        raise ValueError('Host metrics exceed payload bound')
    request = ExportMetricsServiceRequest.FromString(raw)
    if len(request.resource_metrics) != 1:
        raise ValueError('One host resource is required')
    resource = request.resource_metrics[0]
    if len(resource.scope_metrics) != 1:
        raise ValueError('One metrics scope is required')
    scope = resource.scope_metrics[0]
    names, count = set(), 0
    for metric in scope.metrics:
        kind, allowed = METRICS.get(metric.name, (None, None))
        if kind is None or metric.name in names or metric.WhichOneof('data') != kind:
            raise ValueError('Unexpected host metric')
        names.add(metric.name)
        target = getattr(metric, kind)
        if kind == 'sum' and (not target.is_monotonic or target.aggregation_temporality != 2):
            raise ValueError('Cumulative host counters are required')
        for point in target.data_points:
            count += 1
            if count > 4096 or abs(point.time_unix_nano / 1e9 - observed) > 1:
                raise ValueError('Host metrics sample bound exceeded')
            if (point.WhichOneof('value') not in ('as_int', 'as_double') or
                    not math.isfinite(number := getattr(point, point.WhichOneof('value')))
                    or number < 0 or point.flags or len(point.exemplars)):
                raise ValueError('Invalid host measurement')
            if len(point.attributes) > len(allowed):
                raise ValueError('Unexpected host labels')
            keys = set()
            for label in point.attributes:
                if (label.key not in allowed or label.key in keys
                        or label.value.WhichOneof('value') != 'string_value'
                        or len(label.value.string_value) > 128):
                    raise ValueError('Invalid host label')
                keys.add(label.key)
            for key, value in {'platform_collection_transport': 'icmp', 'vps_name': host['name']}.items():
                point.attributes.add(key=key).value.string_value = value
    if not {'system.cpu.time', 'system.memory.usage', 'system.filesystem.usage'} <= names or count < 3:
        raise ValueError('Required host counters are missing')
    resource.resource.Clear()
    resource.schema_url = ''
    for key, value in {'platform.vps.id': host['id'], 'service.instance.id': host['id'],
                       'service.name': 'platform-vps'}.items():
        resource.resource.attributes.add(key=key).value.string_value = value
    scope.scope.Clear()
    scope.scope.name = 'platform.agent.host'
    scope.schema_url = ''
    return request.SerializeToString()
