"""Public proxy use cases and resource ownership checks; no HTTP dependencies."""

from ipaddress import IPv4Address

from platform_backend.common.errors import DomainError

from .models import PoolSpec, ProxyHost


class TrafficService:
    def __init__(self, repository, projects):
        self.repository = repository
        self.projects = projects

    def validate(self, spec):
        if not spec.nodes:
            raise DomainError("invalid_input", "Select at least one public proxy VPS")
        store = self.repository.store
        if any(node.httpPort != 80 for node in spec.nodes) and any(
            route.tls == "automatic" for route in spec.routes
        ):
            raise DomainError("invalid_input", "Automatic TLS needs public port 80")
        for node in spec.nodes:
            host = store.host(node.vpsId)
            if not host:
                raise DomainError("not_found", "Proxy VPS not found")
            if host["status"] != "ready" or not host["mesh_ip"]:
                raise DomainError("conflict", "Proxy VPS must be ready on WireGuard")
            if node.bindAddress == host["mesh_ip"]:
                raise DomainError(
                    "invalid_input",
                    "Public proxy must not bind the private ingress address",
                )
        domains = {}
        for backend in spec.backends:
            project = self.projects.one("projects", backend.projectId)
            app = self.projects.one("applications", backend.applicationId)
            env = self.projects.one("environments", backend.environmentId)
            service = self.projects.one("services", backend.serviceId)
            if (
                app.projectId != project.id
                or env.applicationId != app.id
                or service.applicationId != app.id
            ):
                raise DomainError(
                    "invalid_input",
                    "Backend resources do not belong to the same project/application",
                )
            for replica in backend.replicas:
                host = store.host(replica.vpsId)
                if not host or host["status"] != "ready" or not host["mesh_ip"]:
                    raise DomainError(
                        "conflict", "Replica VPS must be ready on WireGuard"
                    )
                address = IPv4Address(host["mesh_ip"])
                if (
                    not address.is_private
                    or address.is_loopback
                    or address.is_unspecified
                ):
                    raise DomainError(
                        "conflict", "Replica address must belong to the private mesh"
                    )
                # Reserve administrative ports; only application endpoints may be published.
                if replica.port in {22, 53, 1111, 18880}:
                    raise DomainError(
                        "invalid_input",
                        "Reserved infrastructure port cannot be a public upstream",
                    )
            domains[backend.id] = project.id
        owners = {}
        for route in spec.routes:
            owner = domains[route.backendPoolId]
            if route.hostname in owners and owners[route.hostname] != owner:
                raise DomainError(
                    "conflict", "One hostname cannot be shared by different projects"
                )
            owners[route.hostname] = owner

    def create(self, actor, spec):
        actor.require("traffic.manage")
        return self.repository.save(spec, actor, validate=self.validate)

    def update(self, actor, identity, spec, revision):
        actor.require("traffic.manage")
        return self.repository.save(
            spec, actor, identity, revision, validate=self.validate
        )

    def split(self, actor, identity, revision, source_name, name, vps_ids, hostnames):
        actor.require("traffic.manage")
        return self.repository.split(
            identity, revision, source_name, name, vps_ids, hostnames, actor,
            validate=self.validate,
        )

    def list(self, actor):
        actor.require("traffic.read")
        return self.repository.all()

    def get(self, actor, identity):
        actor.require("traffic.read")
        return self.repository.one(identity)

    def deployments(self, actor, identity):
        actor.require("traffic.read")
        return self.repository.deployments(identity)

    def reconcile(self, actor, identity):
        actor.require("traffic.manage")
        self.repository.retry(identity, actor)
        return self.repository.deployments(identity)

    def import_config(self, actor, identity, content, revision):
        actor.require("traffic.manage")
        if len(content.encode()) > 524288:
            raise DomainError("invalid_input", "Configuration exceeds 512 KiB")
        import yaml

        try:
            spec = PoolSpec.model_validate(yaml.safe_load(content))
        except (ValueError, yaml.YAMLError, RecursionError):
            raise DomainError(
                "invalid_input", "Invalid public proxy YAML/JSON configuration"
            ) from None
        return self.update(actor, identity, spec, revision)

    def certificates(self, actor, identity):
        import time

        actor.require("traffic.read")
        pool = self.repository.one(identity)
        records = {
            r["hostname"]: r for r in self.repository.certificate_records(identity)
        }
        operation = self.repository.certificate_operation(identity)
        return {
            "domains": [
                {
                    "hostname": hostname,
                    "expiresAt": records[hostname]["expires_at"]
                    if hostname in records
                    else None,
                    "status": "ready"
                    if hostname in records
                    and records[hostname]["expires_at"] > time.time()
                    else "pending",
                }
                for hostname in sorted(
                    {r.hostname for r in pool.spec.routes if r.tls == "automatic"}
                )
            ],
            "operationId": operation["id"] if operation else None,
            "status": operation["status"] if operation else "pending",
            "error": operation["error"] if operation else None,
        }

    def issue_certificates(self, actor, identity):
        actor.require("traffic.manage")
        job = self.repository.enqueue_certificates(identity, actor)
        return {"operationId": job["id"], "status": job["status"]}

    def delete(self, actor, identity, revision):
        actor.require("traffic.manage")
        previous = self.repository.one(identity)
        spec = PoolSpec(name=previous.spec.name, acmeEmail=previous.spec.acmeEmail)
        self.repository.save(spec, actor, identity, revision)
        return self.repository.deployments(identity)

    def available_hosts(self, actor):
        actor.require("traffic.manage")
        return [
            ProxyHost(id=host["id"], name=host["name"], meshAddress=host["mesh_ip"])
            for host in self.repository.store.list_hosts()
            if host["status"] == "ready" and host["mesh_ip"]
        ]
