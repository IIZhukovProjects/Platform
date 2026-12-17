"""Move only positively-owned public Grafana upstreams and verify the edge."""
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure import traced_http
from platform_backend.modules.traffic.models import PoolSpec, ProxyPool
from platform_backend.modules.traffic.repository import TrafficRepository, pools
from platform_backend.modules.traffic.service import TrafficService
from platform_backend.modules.projects.repository import ProjectRepository
from .monitoring_repository import MonitoringRepository
from .repository import ZoneRepository, grafana_port


class GrafanaPublications:
    def __init__(self, store, check):
        self.store, self.check = store, check
        self.traffic = TrafficService(TrafficRepository(store), ProjectRepository(store.engine))

    def capture(self, zone, source):
        monitor = MonitoringRepository(self.store).get(zone['id'])
        if monitor is None or not monitor.platformProjectId:
            return []
        record = next((r for r in ZoneRepository(self.store).deployment_records(zone['id']) if r['host_id'] == source), None)
        if record is None:
            raise DomainError('conflict', 'Grafana source deployment identity is missing')
        port, result = grafana_port(record['id']), []
        with self.store.engine.connect() as c:
            for raw in c.scalars(select(pools.c.payload)):
                pool = ProxyPool.model_validate_json(raw)
                for backend in pool.spec.backends:
                    if backend.id != 'grafana' or backend.projectId != monitor.platformProjectId:
                        continue
                    replicas = [r.model_dump(mode='json') for r in backend.replicas if r.vpsId == source and r.port == port]
                    if not replicas:
                        continue
                    routes = [r.model_dump(mode='json') for r in pool.spec.routes if r.backendPoolId == backend.id]
                    if not routes or any(r['tls'] != 'automatic' for r in routes):
                        raise DomainError('conflict', 'Public Grafana requires an owned HTTPS route')
                    identity = backend.model_dump(mode='json')
                    identity.pop('replicas')
                    result.append({'poolId': pool.id, 'revision': pool.revision, 'backend': identity,
                        'replicas': replicas, 'routes': routes})
        return result

    def reconcile(self, actor, parent, expected):
        for publication in expected:
            self.check()
            pool = self.traffic.get(actor, publication['poolId'])
            spec = pool.spec.model_dump(mode='json')
            backend = next((b for b in spec['backends'] if b['id'] == publication['backend']['id']), None)
            if backend is None or {k: v for k, v in backend.items() if k != 'replicas'} != publication['backend']:
                raise DomainError('revision_mismatch', 'Grafana backend ownership changed after planning')
            routes = [r for r in spec['routes'] if r['backendPoolId'] == backend['id']]
            if routes != publication['routes']:
                raise DomainError('revision_mismatch', 'Public Grafana routes changed after planning')
            changed = False
            for original in publication['replicas']:
                replica = next((r for r in backend['replicas'] if r['id'] == original['id']), None)
                desired = {**original, 'vpsId': parent['targetVpsId']}
                if replica == desired:
                    continue
                if replica != original or original['vpsId'] != parent['sourceVpsId']:
                    raise DomainError('revision_mismatch', 'Grafana upstream changed after planning')
                replica.update(desired)
                changed = True
            if changed:
                # CAS current revision while preserving unrelated current pool
                # changes made by preceding steps of this approved migration.
                self.traffic.update(actor, pool.id, PoolSpec.model_validate(spec), pool.revision)
                return False
            deployments = self.traffic.deployments(actor, pool.id)
            wanted = {node.vpsId for node in pool.spec.nodes}
            actual = {node.vpsId for node in deployments if node.enabled}
            if not wanted or actual != wanted:
                raise DomainError('conflict', 'Grafana public proxy deployment set is incomplete')
            for node in deployments:
                if not node.enabled:
                    continue
                if node.status in ('failed', 'needs_attention', 'cancelled'):
                    raise DomainError('conflict', 'Grafana edge deployment requires recovery: ' + node.operationId)
                if node.status != 'succeeded' or node.appliedRevision != pool.revision or node.desiredRevision != pool.revision:
                    return False
            for route in routes:
                self.check()
                url = 'https://' + route['hostname'] + route['pathPrefix'].rstrip('/') + '/api/health'
                try:
                    with traced_http.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
                        response = client.get(url)
                        response.raise_for_status()
                        value = response.json()
                except Exception:
                    raise DomainError('unavailable', 'Public Grafana HTTPS health verification failed') from None
                if not isinstance(value, dict) or value.get('database') != 'ok':
                    raise DomainError('unavailable', 'Public Grafana database is not healthy')
        return True
