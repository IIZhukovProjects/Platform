"""Per-instance credentials for managed egress, using existing workload identity."""
import json
from urllib.parse import urlsplit

from sqlalchemy import select, insert

from platform_backend.common.errors import DomainError
from platform_backend.modules.delivery.repository import credentials
from platform_backend.modules.network.egress_contracts import InternetConfiguration
from platform_backend.modules.network.egress_repository import EgressRepository
from platform_backend.modules.network.egress_service import RUNTIME_ROUTE

from .resources import SYSTEM


def needs_identity(dependencies, app, env, component, service):
    if component.egress:
        return True
    with EgressRepository(dependencies.store.engine).transaction() as records:
        _, raw = records.config()
        if not raw:
            return False
        controller = InternetConfiguration.model_validate(raw).controller
        return bool(controller and controller.projectId == app.projectId
            and controller.applicationId == app.id and controller.environmentId == env.id
            and controller.serviceId == service)


def inspect_bindings(dependencies, app, env, component, service, hosts):
    if not component.egress:
        return None
    if urlsplit(dependencies.store.config.public_url).scheme != "https":
        raise DomainError("conflict", "Managed egress discovery requires the HTTPS Platform URL")
    with EgressRepository(dependencies.store.engine).transaction() as records:
        revision, raw = records.config()
        if not raw:
            raise DomainError("conflict", "Configure internet bindings before deployment")
        config = InternetConfiguration.model_validate(raw)
        aliases = {binding.name for binding in config.bindings
                   if (binding.projectId, binding.applicationId, binding.environmentId, binding.serviceId)
                   == (app.projectId, app.id, env.id, service)}
        if set(component.egress.values()) - aliases:
            raise DomainError("conflict", "Managed HTTP connection is not available in this service scope")
        allowed_hosts = {client.sourceVpsId for client in config.topology.clients if client.proxyVpsIds}
        if set(hosts) - allowed_hosts:
            raise DomainError("conflict", "Assign proxy access to every selected application VPS")
        return revision


def instance_environment(dependencies, app, env, component, service, *, instance_id, host_id,
                         release_id, environment, check):
    """Mint once and reuse after retries. No secret enters operation step results."""
    if not needs_identity(dependencies, app, env, component, service):
        return dict(environment), None
    inspect_bindings(dependencies, app, env, component, service, [host_id])
    repository = EgressRepository(dependencies.store.engine)
    cache_id = "runtime-instance:" + instance_id
    expected = {"applicationId": app.id, "environmentId": env.id, "serviceId": service,
                "hostId": host_id, "releaseId": release_id, "egress": dict(component.egress)}

    def cached(records):
        value = records.connection.scalar(select(credentials.c.payload).where(credentials.c.id == cache_id))
        if value is None:
            return None
        value = json.loads(value)
        if any(value.get(key) != item for key, item in expected.items()):
            raise DomainError("conflict", "Instance credential scope changed")
        return value

    check()
    with repository.transaction() as records:
        saved = cached(records)
    if saved is None:
        # Zone/runtime preparation happens outside the network write transaction.
        prepare = (dependencies.observability.prepare if getattr(component, "observability", None)
                   else dependencies.observability.prepare_identity)
        record, runtime = prepare(SYSTEM, app.id, env.id, service)
        additions = dict(runtime.environment)
        token = additions.get("PLATFORM_RUNTIME_CREDENTIAL") or additions["PLATFORM_OBSERVABILITY_CREDENTIAL"]
        additions["PLATFORM_RUNTIME_CREDENTIAL"] = token
        additions["PLATFORM_API_URL"] = dependencies.store.config.public_url
        for name in component.egress:
            prefix = name.upper().replace("-", "_")
            additions[prefix + "_EGRESS_URL"] = dependencies.store.config.public_url.rstrip("/") + RUNTIME_ROUTE
            additions[prefix + "_EGRESS_TOKEN"] = token
        check()
        with repository.transaction() as records:
            check(records.connection)
            saved = cached(records)
            if saved is None:
                # Credential, location and encrypted delivery cache commit together.
                dependencies.observability.repository.create(record, connection=records.connection)
                records.bind_location(record["id"], instance_id, host_id, release_id)
                saved = {**expected, "identityId": record["id"],
                         "encrypted": dependencies.store.encrypt(additions)}
                records.connection.execute(insert(credentials).values(id=cache_id, payload=json.dumps(saved)))
    current = dependencies.observability.repository.get(saved["identityId"])
    if not current or current["revoked"]:
        raise DomainError("conflict", "Instance credential has been revoked")
    return {**environment, **dependencies.store.decrypt(saved["encrypted"])}, saved["identityId"]
