"""Serialized desired state and immutable per-node jobs, shared by API replicas."""

import json
import time
import re
from ipaddress import IPv4Address
from urllib.parse import urlsplit
from contextlib import contextmanager
from uuid import uuid4

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata
from sqlalchemy import (
    Column,
    Float,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    delete,
    insert,
    select,
    update,
)

from .models import NodeDeployment, PoolSpec, ProxyPool

pools = Table(
    "traffic_pools",
    metadata,
    Column("id", String, primary_key=True),
    Column("revision", Integer, nullable=False),
    Column("payload", Text, nullable=False),
)
nodes = Table(
    "traffic_nodes",
    metadata,
    Column("host_id", String, primary_key=True),
    Column("pool_id", ForeignKey(pools.c.id), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("enabled", Integer, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("applied_revision", Integer),
    Column("observation", Text),
    Column("observation_job_id", String),
    Column("job_id", String, nullable=False),
)

certificates = Table(
    "traffic_certificates",
    metadata,
    Column("pool_id", ForeignKey(pools.c.id), primary_key=True),
    Column("hostname", String, primary_key=True),
    Column("credential", Text, nullable=False),
    Column("expires_at", Float, nullable=False),
)

certificate_runs = Table(
    "traffic_certificate_runs",
    metadata,
    Column("pool_id", ForeignKey(pools.c.id), primary_key=True),
    Column("job_id", String, nullable=False),
)

references = Table(
    "traffic_resource_references",
    metadata,
    Column("pool_id", ForeignKey(pools.c.id), primary_key=True),
    Column("kind", String, primary_key=True),
    Column("resource_id", String, primary_key=True),
)


def resource_referenced(connection, kind, identity):
    return (
        connection.execute(
            select(references.c.pool_id)
            .where(references.c.kind == kind, references.c.resource_id == identity)
            .limit(1)
        ).first()
        is not None
    )


class TrafficRepository:
    def __init__(self, store):
        self.store = store
        self.engine = store.engine

    @contextmanager
    def transaction(self):
        with self.engine.begin() as c:
            if self.engine.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                c.exec_driver_sql("SELECT pg_advisory_xact_lock(721411)")
                c.exec_driver_sql("SELECT pg_advisory_xact_lock(721450)")
            from platform_backend.infrastructure.execution import checkpoint
            checkpoint(c)
            yield c

    def _one(self, c, identity):
        row = c.execute(select(pools).where(pools.c.id == identity)).mappings().first()
        if not row:
            raise DomainError("not_found", "Public proxy pool not found")
        return ProxyPool(
            id=row["id"],
            revision=row["revision"],
            spec=PoolSpec.model_validate_json(row["payload"]),
        )

    def one(self, identity):
        with self.engine.connect() as c:
            return self._one(c, identity)

    def all(self):
        with self.engine.connect() as c:
            return [
                ProxyPool(
                    id=r.id,
                    revision=r.revision,
                    spec=PoolSpec.model_validate_json(r.payload),
                )
                for r in c.execute(select(pools).order_by(pools.c.id))
            ]

    def public_otlp_endpoint(self, zone_id, expected_backends):
        """Prove a canonical write-only edge; never trust an arbitrary URL/ref."""
        from platform_backend.modules.observability.repository import ZoneRepository, AVAILABLE_SITE_HA_VERSION, ingestion_port
        from platform_backend.modules.vps.repository import jobs

        public = urlsplit(self.store.config.public_url)
        if (public.scheme != 'https' or not public.hostname or public.username or public.password
                or public.port not in (None, 443) or public.path not in ('', '/')
                or public.query or public.fragment or not re.fullmatch(r'obs_[A-Za-z0-9_-]{1,100}', zone_id)):
            return None
        zones = ZoneRepository(self.store)
        zone = zones.one(zone_id)
        rows = zones.deployment_records(zone_id)
        if zone.ingestionMode != 'available-site' or not zone.recovery or len(rows) != 2:
            return None
        expected = set(expected_backends)
        actual = set()
        healthy_gateways = 0
        for row in rows:
            host = self.store.host(row['host_id'])
            job = self.store.get_job(row['job_id'])
            if not job or job['status'] != 'succeeded':
                job = self.store.last_successful_job(row['host_id'], 'observability.deploy', f"{zone_id}:{row['site']}:")
            outcome = json.loads(job['result'] or '{}') if job else {}
            if (not host or host['mesh_ip'] != row['mesh_ip']
                    or not job or job['status'] != 'succeeded'
                    or outcome.get('bundleVersion', 0) < AVAILABLE_SITE_HA_VERSION
                    or outcome.get('ingestionMode') != 'available-site'):
                return None
            healthy_gateways += host['status'] == 'ready'
            ip = IPv4Address(row['mesh_ip'])
            if not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified:
                return None
            actual.add((row['host_id'], str(ip), ingestion_port(row['id'])))
        if len(expected) != 2 or actual != expected or not healthy_gateways:
            return None
        prefix = '/otlp/' + zone_id + '/'
        hostname = public.hostname.lower().rstrip('.')
        with self.engine.connect() as c:
            for record in c.execute(select(pools)).mappings():
                pool = ProxyPool(id=record['id'], revision=record['revision'], spec=PoolSpec.model_validate_json(record['payload']))
                matches = [r for r in pool.spec.routes if r.hostname == hostname and r.pathPrefix == prefix
                    and r.tls == 'automatic' and r.stripPrefix and r.retryNonIdempotent and r.allowedMethods == ['POST']
                    and r.maxBodyBytes is not None and r.maxBodyBytes >= 4 * 1024**2
                    and r.upstreamTimeoutSeconds is not None and r.upstreamTimeoutSeconds <= 5]
                if len(matches) != 1 or any(r.hostname == hostname and r.pathPrefix != prefix
                        and r.pathPrefix.startswith(prefix) for r in pool.spec.routes):
                    continue
                backend = next(b for b in pool.spec.backends if b.id == matches[0].backendPoolId)
                replicas = set()
                for replica in backend.replicas:
                    host = self.store.host(replica.vpsId, connection=c)
                    if replica.state != 'ready' or not host:
                        break
                    replicas.add((replica.vpsId, host['mesh_ip'], replica.port))
                else:
                    if len(backend.replicas) != 2 or replicas != expected or len(pool.spec.nodes) < 2:
                        continue
                    cert = c.execute(select(certificates.c.hostname).where(certificates.c.pool_id == pool.id,
                        certificates.c.hostname == hostname, certificates.c.expires_at > time.time())).first()
                    assignments = list(c.execute(select(nodes).where(nodes.c.pool_id == pool.id)).mappings())
                    if not cert or {n.vpsId for n in pool.spec.nodes} != {a['host_id'] for a in assignments}:
                        continue
                    healthy_ingress = 0
                    for assignment in assignments:
                        observed = json.loads(assignment['observation'] or '{}')
                        # A pending retry/agent outage does not erase the last
                        # applied immutable revision of this route.
                        outcome = {}
                        for applied in c.execute(select(jobs.c.input, jobs.c.result).where(
                                jobs.c.host_id == assignment['host_id'], jobs.c.kind == 'traffic.apply',
                                jobs.c.status == 'succeeded').order_by(jobs.c.created_at.desc())).mappings():
                            payload = json.loads(applied['input'])
                            if (payload.get('poolId') == pool.id and payload.get('revision') == pool.revision
                                    and payload.get('enabled')):
                                outcome = json.loads(applied['result'] or '{}')
                                break
                        if (not assignment['enabled'] or assignment['revision'] != pool.revision
                                or assignment['applied_revision'] != pool.revision
                                or not any(v.get('hostname') == hostname and v.get('status') == 'ready' for v in outcome.get('certificates', []))):
                            break
                        if (observed.get('state') == 'running' and observed.get('revision') == pool.revision
                                and 0 <= time.time() - observed.get('checkedAt', 0) <= 180):
                            healthy_ingress += 1
                    else:
                        if healthy_ingress:
                            return 'https://' + hostname + prefix.rstrip('/')
        return None

    def save(self, spec, actor, identity=None, revision=None, validate=None):
        with self.transaction() as c:
            if validate:
                validate(spec)
            from platform_backend.modules.vps.migration_authority import require_scheduling_authority
            for host_id in sorted({node.vpsId for node in spec.nodes} | {replica.vpsId for backend in spec.backends for replica in backend.replicas}):
                host = self.store.host(host_id, connection=c)
                if host:
                    require_scheduling_authority(host)
            if identity:
                previous = self._one(c, identity)
                if previous.revision != revision:
                    raise DomainError(
                        "revision_mismatch", "Proxy configuration has changed"
                    )
                from platform_backend.modules.vps.migration_authority import require_scheduling_authority
                involved_hosts = {node.vpsId for value in (previous.spec, spec) for node in value.nodes}
                involved_hosts.update(replica.vpsId for value in (previous.spec, spec) for backend in value.backends for replica in backend.replicas)
                for host_id in sorted(involved_hosts):
                    host = self.store.host(host_id, connection=c)
                    if host:
                        require_scheduling_authority(host)
                generation = revision + 1
            else:
                identity = "edge_" + uuid4().hex
                generation = 1
            hostnames = {r.hostname for r in spec.routes}
            if c.execute(
                select(references.c.pool_id)
                .where(
                    references.c.kind == "domains",
                    references.c.resource_id.in_(hostnames),
                    references.c.pool_id != identity,
                )
                .limit(1)
            ).first():
                raise DomainError(
                    "conflict", "Domain is still served by another public proxy pool"
                )
            for other in c.execute(
                select(pools).where(pools.c.id != identity)
            ).mappings():
                occupied = {
                    r.hostname
                    for r in PoolSpec.model_validate_json(other["payload"]).routes
                }
                if occupied & hostnames:
                    raise DomainError(
                        "conflict", "Domain already belongs to another proxy pool"
                    )
            for node in spec.nodes:
                assignment = c.execute(
                    select(nodes.c.pool_id).where(nodes.c.host_id == node.vpsId)
                ).scalar_one_or_none()
                if assignment and assignment != identity:
                    raise DomainError(
                        "conflict", "VPS already belongs to another public proxy pool"
                    )
            values = {"revision": generation, "payload": spec.model_dump_json()}
            if generation == 1:
                c.execute(insert(pools).values(id=identity, **values))
            else:
                c.execute(update(pools).where(pools.c.id == identity).values(**values))
            self._add_references(c, identity, spec)
            desired = {node.vpsId for node in spec.nodes}
            previous_hosts = set(
                c.execute(
                    select(nodes.c.host_id).where(nodes.c.pool_id == identity)
                ).scalars()
            )
            for host_id in sorted(desired | previous_hosts):
                previous_node = (
                    c.execute(select(nodes).where(nodes.c.host_id == host_id))
                    .mappings()
                    .first()
                )
                self._assign(
                    c, host_id, identity, generation, host_id in desired, actor,
                    previous_node, f"{identity}:{generation}",
                )
            return ProxyPool(id=identity, revision=generation, spec=spec)

    def _handoff(self, c, previous):
        if not previous or previous["applied_revision"] == previous["revision"]:
            return {}
        from platform_backend.modules.vps.repository import jobs

        source = c.execute(
            select(jobs.c.input).where(jobs.c.id == previous["job_id"])
        ).scalar_one_or_none()
        if source is None:
            return {}
        payload = json.loads(source)
        return {key: payload[key] for key in ("oldPoolId", "oldRevision") if key in payload}

    def _assign(self, c, host_id, pool_id, revision, enabled, actor, previous, key, handoff=None):
        generation = previous["generation"] + 1 if previous else 1
        job = self.store.enqueue(
            host_id,
            "traffic.apply",
            {
                "poolId": pool_id, "revision": revision, "generation": generation,
                "enabled": enabled, "requestedBy": actor.user_id,
                **(self._handoff(c, previous) if handoff is None else handoff),
            },
            key,
            connection=c,
        )
        record = {
            "pool_id": pool_id, "revision": revision, "generation": generation,
            "enabled": int(enabled), "job_id": job["id"],
        }
        if previous:
            if previous["pool_id"] != pool_id:
                record.update(applied_revision=None, observation=None, observation_job_id=None)
            c.execute(update(nodes).where(nodes.c.host_id == host_id).values(**record))
        else:
            c.execute(insert(nodes).values(host_id=host_id, **record))

    @staticmethod
    def _partition(spec, name, host_ids, hostnames):
        selected = [route for route in spec.routes if route.hostname in hostnames]
        backend_ids = {route.backendPoolId for route in selected}
        return PoolSpec.model_validate({
            **spec.model_dump(),
            "name": name,
            "nodes": [node for node in spec.nodes if node.vpsId in host_ids],
            "backends": [backend for backend in spec.backends if backend.id in backend_ids],
            "routes": selected,
        })

    def split(self, identity, revision, source_name, name, vps_ids, hostnames, actor, validate):
        with self.transaction() as c:
            original = self._one(c, identity)
            if original.revision != revision:
                raise DomainError("revision_mismatch", "Proxy configuration has changed")
            moved_hosts, moved_names = set(vps_ids), set(hostnames)
            original_hosts = {node.vpsId for node in original.spec.nodes}
            original_names = {route.hostname for route in original.spec.routes}
            if not (
                moved_hosts and len(moved_hosts) == len(vps_ids) and moved_hosts < original_hosts
                and moved_names and len(moved_names) == len(hostnames) and moved_names < original_names
            ):
                raise DomainError("invalid_input", "Select distinct nodes and domains from the source")
            assignments = {
                row["host_id"]: row
                for row in c.execute(select(nodes).where(nodes.c.pool_id == identity)).mappings()
            }
            if set(assignments) != original_hosts or any(
                not row["enabled"] or row["applied_revision"] != revision
                for row in assignments.values()
            ):
                raise DomainError("conflict", "Wait for the current ingress revision before splitting")
            source = self._partition(
                original.spec, source_name, original_hosts - moved_hosts,
                original_names - moved_names,
            )
            target = self._partition(original.spec, name, moved_hosts, moved_names)
            validate(source)
            validate(target)
            certs = list(c.execute(select(certificates).where(
                certificates.c.pool_id == identity,
                certificates.c.hostname.in_(moved_names),
                certificates.c.expires_at > time.time(),
            )).mappings())
            required_certs = {route.hostname for route in target.routes if route.tls == "automatic"}
            if required_certs - {row["hostname"] for row in certs}:
                raise DomainError("conflict", "Wait for active TLS certificates before splitting")
            next_revision = revision + 1
            new_id = "edge_" + uuid4().hex
            c.execute(update(pools).where(pools.c.id == identity).values(
                revision=next_revision, payload=source.model_dump_json(),
            ))
            c.execute(insert(pools).values(id=new_id, revision=1, payload=target.model_dump_json()))
            self._add_references(c, new_id, target)
            for row in certs:
                c.execute(insert(certificates).values(**{**row, "pool_id": new_id}))
            for host_id, previous in assignments.items():
                moved = host_id in moved_hosts
                pool_id, node_revision = (new_id, 1) if moved else (identity, next_revision)
                handoff = {"oldPoolId": identity, "oldRevision": next_revision} if moved else {}
                self._assign(
                    c, host_id, pool_id, node_revision, True, actor, previous,
                    f"{pool_id}:{node_revision}", handoff,
                )
            return {
                "source": ProxyPool(id=identity, revision=next_revision, spec=source),
                "target": ProxyPool(id=new_id, revision=1, spec=target),
            }

    def retry(self, identity, actor):
        with self.transaction() as c:
            self._one(c, identity)
            for row in c.execute(select(nodes).where(nodes.c.pool_id == identity)).mappings():
                self._assign(
                    c, row["host_id"], identity, row["revision"], bool(row["enabled"]),
                    actor, row, uuid4().hex,
                )

    def assignment(self, host_id):
        with self.engine.connect() as c:
            row = (
                c.execute(select(nodes).where(nodes.c.host_id == host_id))
                .mappings()
                .first()
            )
            return dict(row) if row else None

    def deployments(self, identity):
        with self.engine.connect() as c:
            self._one(c, identity)
            records = (
                c.execute(select(nodes).where(nodes.c.pool_id == identity))
                .mappings()
                .all()
            )
        result = []
        for r in records:
            job = self.store.get_job(r["job_id"])
            outcome = json.loads(job["result"]) if job else {}
            observed = json.loads(r["observation"]) if r["observation"] else {}
            result.append(
                NodeDeployment(
                    runtimeStatus=(
                        "stale"
                        if observed and observed.get("checkedAt", 0) < time.time() - 180
                        else observed.get("state", "unknown")
                    ),
                    checkedAt=observed.get("checkedAt"),
                    runtimeError=observed.get("errorCode"),
                    vpsId=r["host_id"],
                    desiredRevision=r["revision"],
                    appliedRevision=r["applied_revision"],
                    enabled=bool(r["enabled"]),
                    operationId=r["job_id"],
                    status=job["status"] if job else "needs_attention",
                    error=job["error"] if job else "MISSING_OPERATION",
                    certificates=outcome.get("certificates", []),
                )
            )
        return result

    def _add_references(self, c, identity, spec):
        for backend in spec.backends:
            for kind, value in (
                ("projects", backend.projectId),
                ("applications", backend.applicationId),
                ("environments", backend.environmentId),
                ("services", backend.serviceId),
                *[("vps", replica.vpsId) for replica in backend.replicas],
            ):
                if not resource_referenced_by_pool(c, identity, kind, value):
                    c.execute(
                        insert(references).values(
                            pool_id=identity, kind=kind, resource_id=value
                        )
                    )

        for route in spec.routes:
            if not resource_referenced_by_pool(c, identity, "domains", route.hostname):
                c.execute(
                    insert(references).values(
                        pool_id=identity, kind="domains", resource_id=route.hostname
                    )
                )

    def acknowledge(self, host_id, job_id, revision):
        with self.transaction() as c:
            assignment = (
                c.execute(
                    select(nodes).where(
                        nodes.c.host_id == host_id, nodes.c.job_id == job_id
                    )
                )
                .mappings()
                .first()
            )
            if not assignment:
                return
            c.execute(
                update(nodes)
                .where(nodes.c.host_id == host_id, nodes.c.job_id == job_id)
                .values(applied_revision=revision)
            )
            pool = self._one(c, assignment["pool_id"])
            behind = c.execute(
                select(nodes.c.host_id).where(
                    nodes.c.pool_id == pool.id,
                    (nodes.c.applied_revision.is_(None))
                    | (nodes.c.applied_revision != pool.revision),
                )
            ).first()
            if not behind:
                c.execute(delete(references).where(references.c.pool_id == pool.id))
                self._add_references(c, pool.id, pool.spec)

    def record_observation(self, host_id, pool_id, value):
        with self.transaction() as c:
            c.execute(
                update(nodes)
                .where(nodes.c.host_id == host_id, nodes.c.pool_id == pool_id)
                .values(observation=json.dumps(value))
            )

    def schedule_observations(self):
        from platform_backend.modules.vps.repository import jobs

        with self.transaction() as c:
            for record in (
                c.execute(select(nodes).where(nodes.c.enabled == 1)).mappings().all()
            ):
                observed = (
                    json.loads(record["observation"]) if record["observation"] else {}
                )
                if observed.get("checkedAt", 0) > time.time() - 60:
                    continue
                previous = c.execute(
                    select(jobs.c.status).where(
                        jobs.c.id == record["observation_job_id"]
                    )
                ).scalar_one_or_none()
                if previous in ("queued", "running"):
                    continue
                job = self.store.enqueue(
                    record["host_id"],
                    "traffic.observe",
                    {"poolId": record["pool_id"], "requestedBy": "service:control"},
                    str(int(time.time() // 60)) + ":" + record["pool_id"],
                    connection=c,
                )
                c.execute(
                    update(nodes)
                    .where(nodes.c.host_id == record["host_id"])
                    .values(observation_job_id=job["id"])
                )

    def certificate_operation(self, identity):
        with self.engine.connect() as c:
            job_id = c.execute(
                select(certificate_runs.c.job_id).where(
                    certificate_runs.c.pool_id == identity
                )
            ).scalar_one_or_none()
        return self.store.get_job(job_id) if job_id else None

    def enqueue_certificates(self, identity, actor, *, scheduled=False):
        with self.transaction() as c:
            pool = self._one(c, identity)
            if not pool.spec.nodes:
                raise DomainError("conflict", "Proxy pool is being deleted")
            old_id = c.execute(
                select(certificate_runs.c.job_id).where(
                    certificate_runs.c.pool_id == identity
                )
            ).scalar_one_or_none()
            from platform_backend.modules.vps.repository import jobs

            old = (
                c.execute(select(jobs).where(jobs.c.id == old_id)).mappings().first()
                if old_id
                else None
            )
            if old and (
                old["status"] in ("queued", "running")
                or (scheduled and old["created_at"] > time.time() - 3600)
            ):
                return dict(old)
            job = self.store.enqueue(
                pool.spec.nodes[0].vpsId,
                "traffic.certificates",
                {
                    "poolId": identity,
                    "revision": pool.revision,
                    "requestedBy": actor.user_id,
                },
                uuid4().hex,
                connection=c,
            )
            if old_id:
                c.execute(
                    update(certificate_runs)
                    .where(certificate_runs.c.pool_id == identity)
                    .values(job_id=job["id"])
                )
            else:
                c.execute(
                    insert(certificate_runs).values(pool_id=identity, job_id=job["id"])
                )
            return job

    def certificate_records(self, identity):
        with self.engine.connect() as c:
            return [
                dict(row)
                for row in c.execute(
                    select(certificates).where(certificates.c.pool_id == identity)
                ).mappings()
            ]

    def save_certificate(self, identity, hostname, credential, expires_at):
        with self.transaction() as c:
            pool = self._one(c, identity)
            if hostname not in {
                r.hostname for r in pool.spec.routes if r.tls == "automatic"
            }:
                raise DomainError(
                    "conflict", "Domain is no longer part of this proxy pool"
                )
            where = (
                certificates.c.pool_id == identity,
                certificates.c.hostname == hostname,
            )
            values = {
                "credential": self.store.encrypt(credential),
                "expires_at": expires_at,
            }
            if c.execute(select(certificates.c.hostname).where(*where)).first():
                c.execute(update(certificates).where(*where).values(**values))
            else:
                c.execute(
                    insert(certificates).values(
                        pool_id=identity, hostname=hostname, **values
                    )
                )

    def release(self, host_id, job_id):
        with self.transaction() as c:
            assignment = (
                c.execute(
                    select(nodes).where(
                        nodes.c.host_id == host_id,
                        nodes.c.job_id == job_id,
                        nodes.c.enabled == 0,
                    )
                )
                .mappings()
                .first()
            )
            if not assignment:
                return
            pool_id = assignment["pool_id"]
            c.execute(
                delete(nodes).where(
                    nodes.c.host_id == host_id,
                    nodes.c.job_id == job_id,
                    nodes.c.enabled == 0,
                )
            )
            pool = self._one(c, pool_id)
            if (
                not pool.spec.nodes
                and not c.execute(
                    select(nodes.c.host_id).where(nodes.c.pool_id == pool_id)
                ).first()
            ):
                c.execute(delete(references).where(references.c.pool_id == pool_id))
                c.execute(delete(certificates).where(certificates.c.pool_id == pool_id))
                c.execute(
                    delete(certificate_runs).where(
                        certificate_runs.c.pool_id == pool_id
                    )
                )
                c.execute(delete(pools).where(pools.c.id == pool_id))


def resource_referenced_by_pool(connection, identity, kind, value):
    return (
        connection.execute(
            select(references.c.pool_id).where(
                references.c.pool_id == identity,
                references.c.kind == kind,
                references.c.resource_id == value,
            )
        ).first()
        is not None
    )


def vps_public_consumers(engine, host_id):
    with engine.connect() as c:
        reserved = (
            c.execute(select(nodes.c.pool_id).where(nodes.c.host_id == host_id))
            .scalars()
            .all()
        )
        replicas = (
            c.execute(
                select(references.c.pool_id).where(
                    references.c.kind == "vps", references.c.resource_id == host_id
                )
            )
            .scalars()
            .all()
        )
        return sorted(set(reserved) | set(replicas))
