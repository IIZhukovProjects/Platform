"""Fixed PromQL for an authorized VPS in its assigned infrastructure tenant."""

import hashlib
import json
import math
from datetime import UTC, datetime, timedelta

from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.repository import host_project_ids

from .models import MetricSeries
from .otlp_gateway import INFRASTRUCTURE_SCOPE
from .repository import CollectorRepository, MonitoringRepository


def expressions(host_id):
    match = "platform_vps_id=" + json.dumps(host_id)
    return matched_expressions(match)


def matched_expressions(match):
    def selected(transport):
        label = 'platform_collection_transport' + ('="icmp"' if transport else '!="icmp"')
        cpu = f'system_cpu_time{{{match},{label},state="idle"}}'
        # The collector reports used separately. Summing states counts reclaimable cache and overlapping slab.
        ram = f'system_memory_usage{{{match},{label},state="used"}}'
        disk = f'system_filesystem_usage{{{match},{label},mountpoint="/",state="used"}}'
        return {'cpu_usage_ratio': (f'clamp(1 - avg by (platform_vps_id) (rate({cpu}[2m])), 0, 1)', 'ratio'),
                'memory_used_bytes': (f'max by (platform_vps_id) ({ram})', 'bytes'),
                'disk_used_bytes': (f'max by (platform_vps_id) ({disk})', 'bytes')}
    primary, legacy = selected(True), selected(False)
    return {key: (f'({value}) or on (platform_vps_id) ({legacy[key][0]})', unit)
            for key, (value, unit) in primary.items()}


def point(value):
    try:
        stamp, number = map(float, value)
        if math.isfinite(stamp) and math.isfinite(number):
            return datetime.fromtimestamp(stamp, UTC), number
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


class HostMetrics:
    def __init__(self, queries):
        self.queries = queries
        self.zones = queries.zones.repository
        self.store = self.zones.store
        self.collectors = CollectorRepository(self.store)

    def latest_many(self, actor, host_ids):
        """One fixed, bounded query per zone; never accept arbitrary PromQL."""
        import re
        from platform_backend.modules.vps.repository import host_projects_map
        ids = tuple(dict.fromkeys(host_ids))
        if not 1 <= len(ids) <= 100 or any(not re.fullmatch(r'[a-zA-Z0-9_-]{1,90}', h) for h in ids):
            raise DomainError('invalid_input', 'Request 1 to 100 VPS ids')
        hosts = {h['id']: h for h in self.store.list_hosts() if h['id'] in ids}
        projects = host_projects_map(self.store, ids)
        allowed, errors = [], {}
        for host_id in ids:
            try:
                if host_id not in hosts:
                    raise DomainError('not_found', 'VPS not found')
                actor.require('vps.read', projects[host_id])
                actor.require('vps.metrics.read', projects[host_id])
                allowed.append(host_id)
            except DomainError as exc:
                errors[host_id] = {'code': exc.code.upper(), 'message': str(exc)}
        if not allowed:
            return [], errors
        collectors = self.collectors.many(allowed)
        zones = self.zones.list()
        native = next((v.zoneId for v in MonitoringRepository(self.store).list() if v.enabled), None)
        groups = {}
        for host_id in allowed:
            collector = collectors.get(host_id)
            zone = collector['zone_id'] if collector and collector['enabled'] else next((
                z.id for z in zones if z.primary.vpsId == host_id or
                (z.recovery and z.recovery.vpsId == host_id)), native)
            if not zone:
                errors[host_id] = {'code':'NOT_FOUND', 'message':'VPS has no active collector'}
            else:
                groups.setdefault(zone, []).append(host_id)
        end = datetime.now(UTC).replace(microsecond=0)
        series = []
        for zone, group in groups.items():
            match = 'platform_vps_id=~' + json.dumps('|'.join(re.escape(h) for h in group))
            queries = matched_expressions(match)
            query = ' or '.join(f'label_replace(({expression}), "platform_metric", "{name}", "", ".*")'
                for name,(expression,_) in queries.items())
            try:
                response = self.queries.query_zone(zone, INFRASTRUCTURE_SCOPE, 'metrics', {'query':query})
                if response.get('status') != 'success':
                    raise DomainError('upstream_unavailable', 'Mimir did not return a valid result')
            except DomainError as exc:
                for host_id in group:
                    errors[host_id] = {'code':exc.code.upper(), 'message':str(exc)}
                continue
            points = {}
            for row in response.get('data',{}).get('result',[]):
                labels = row.get('metric',{});host_id=labels.get('platform_vps_id');name=labels.get('platform_metric')
                if host_id in group and name in queries:
                    value=point(row.get('value'));points[host_id,name]=[value] if value else []
            for host_id in group:
                for name,(_,unit) in queries.items():
                    rows=points.get((host_id,name),[])
                    series.append(MetricSeries(id='metric_'+hashlib.sha256(f'{host_id}:{name}'.encode()).hexdigest()[:24],
                        target={'type':'vps','id':host_id},metric=name,unit=unit,aggregation='promql',
                        fromAt=end,toAt=end,stepSeconds=30,points=rows,
                        availability='available' if rows else 'unavailable',
                        missingReason=None if rows else 'Нет измерений в Mimir',
                        observedAt=rows[-1][0] if rows else end))
        return series, errors

    def authorized_zone(self, actor, host_id):
        host = self.store.host(host_id)
        if host is None:
            raise DomainError("not_found", "VPS not found")
        projects = host_project_ids(self.store, host_id)
        actor.require("vps.read", projects)
        actor.require("vps.metrics.read", projects)
        collector = self.collectors.get(host_id)
        zone_id = (
            collector["zone_id"]
            if collector and collector["enabled"]
            else next(
                (
                    zone.id
                    for zone in self.zones.list()
                    if zone.primary.vpsId == host_id
                    or (zone.recovery and zone.recovery.vpsId == host_id)
                ),
                None,
            )
        )
        if not zone_id:
            native = next((config for config in MonitoringRepository(self.store).list() if config.enabled), None)
            zone_id = native.zoneId if native else None
        if not zone_id:
            raise DomainError("not_found", "VPS has no active collector")
        return zone_id

    def read(self, actor, host_id, seconds, step, latest=False):
        zone_id = self.authorized_zone(actor, host_id)
        queries = expressions(host_id)
        query = " or ".join(
            f'label_replace(({expression}), "platform_metric", "{name}", "", ".*")'
            for name, (expression, _) in queries.items()
        )
        end = datetime.now(UTC).replace(microsecond=0)
        start = end - timedelta(seconds=seconds)
        step = max(step, math.ceil(seconds / 999))
        params = {"query": query}
        if not latest:
            params.update(
                start=int(start.timestamp()), end=int(end.timestamp()), step=step
            )
        response = self.queries.query_zone(
            zone_id,
            INFRASTRUCTURE_SCOPE,
            "metrics" if latest else "metrics/range",
            params,
        )
        if response.get("status") != "success":
            raise DomainError(
                "upstream_unavailable", "Mimir did not return a valid result"
            )
        points = {}
        for series in response.get("data", {}).get("result", []):
            name = series.get("metric", {}).get("platform_metric")
            values = [series.get("value")] if latest else series.get("values", [])
            points[name] = [sample for value in values if (sample := point(value))]
        return [
            MetricSeries(
                id="metric_"
                + hashlib.sha256(f"{host_id}:{name}".encode()).hexdigest()[:24],
                target={"type": "vps", "id": host_id},
                metric=name,
                unit=unit,
                aggregation="promql",
                fromAt=start,
                toAt=end,
                stepSeconds=step,
                points=(rows := points.get(name, [])),
                availability="available" if rows else "unavailable",
                missingReason=None if rows else "Нет измерений в Mimir",
                observedAt=rows[-1][0] if rows else end,
            )
            for name, (_, unit) in queries.items()
        ], step
