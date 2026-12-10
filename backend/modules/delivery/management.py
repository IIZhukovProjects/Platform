"""Manual build, environment configuration, planning and confirmation."""

import hashlib
import json
import time

from platform_backend.common.errors import DomainError
from platform_backend.modules.projects.models import Service
from platform_backend.modules.projects.repository import now

from .contracts import ActiveEnvironment, Manifest, Plan, TargetSettings
from .planning import ZERO, add, amount, fits, placement, subtract, workload_resources
from .repository import identifier, jobs, plans, releases, snapshots


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class Delivery:
    def __init__(self, repository, catalog, source, dependencies):
        self.repository, self.catalog = repository, catalog
        self.source, self.dependencies = source, dependencies

    def app(self, actor, ident, action):
        app = self.catalog.one("applications", ident)
        actor.require(action, [app.projectId])
        return app

    def environment(self, actor, application, ident, action):
        app = self.app(actor, application, action)
        env = self.catalog.one("environments", ident)
        if env.applicationId != app.id:
            raise DomainError("not_found", "Environment not found in application")
        return app, env

    def listing(self, actor, application):
        app = self.app(actor, application, "application.read")
        # Catalog reads use their own checkout. Complete them before holding a
        # delivery transaction, so concurrent page loads cannot exhaust the pool.
        environments = self.catalog.all("environments", application_id=app.id)
        with self.repository.transaction() as records:
            states = [
                records.environment(env.id)
                for env in environments
            ]
            return {
                "operations": records.list(jobs, app.id),
                "releases": records.list(releases, app.id),
                "environments": states,
                "canDeploy": actor.allows("application.deploy", [app.projectId]),
                "canConfigure": actor.allows("application.delivery.configure"),
            }

    def overview(self, actor, project_id=None, application_id=None, vps_id=None):
        if project_id:
            actor.require('application.read', [project_id])
            if not application_id:
                self.catalog.one('projects', project_id)
        if application_id:
            selected = self.app(actor, application_id, 'application.read')
            if project_id and selected.projectId != project_id:
                raise DomainError('not_found', 'Application not found in project')
            candidates = [selected]
        else:
            candidates = self.catalog.all('applications', **({'project_id': project_id} if project_id else {}))
        apps = [a for a in candidates if actor.allows('application.read', [a.projectId])]
        ids = {a.id for a in apps}
        envs = self.catalog.for_applications('environments', ids)
        values = self.repository.overview(ids, [e.id for e in envs])
        deliveries = {}
        for app in apps:
            states = []
            for env in envs:
                if env.applicationId != app.id:
                    continue
                state = values['states'].get(env.id, {})
                active = state.get('active')
                states.append(dict(id=env.id, operationId=state.get('operationId'),
                    needsAttention=state.get('needsAttention', False), active=(dict(
                        releaseId=active['releaseId'], deploymentId=active.get('deploymentId'),
                        instances=[{k: i[k] for k in ('id', 'component', 'serviceId', 'vpsId', 'ip', 'port', 'resources') if k in i}
                            for i in active['instances'] if not vps_id or i.get('vpsId') == vps_id]) if active else None)))
            if vps_id:
                states = [s for s in states if s['active'] and s['active']['instances']]
                if not states:
                    continue
            operations = []
            for row in values['operations']:
                if row['applicationId'] != app.id:
                    continue
                public = {k: row.get(k) for k in ('id', 'applicationId', 'environmentId', 'kind',
                    'status', 'createdAt', 'startedAt', 'finishedAt', 'error')}
                public['steps'] = [{k: s.get(k) for k in ('name', 'status', 'startedAt', 'finishedAt')}
                                   for s in row.get('steps', [])]
                public['result'] = (dict(releaseId=row['result'].get('releaseId'))
                                    if row.get('result') else None)
                operations.append(public)
            active_ids = {s['active']['releaseId'] for s in states if s['active']}
            deliveries[app.id] = dict(environments=states, operations=operations,
                releases=[r for r in values['releases'] if r['id'] in active_ids])
        if vps_id:
            apps = [a for a in apps if a.id in deliveries]
            env_ids = {e['id'] for d in deliveries.values() for e in d['environments']}
            envs = [e for e in envs if e.id in env_ids]
        names = self.catalog.names('projects', {a.projectId for a in apps
            if actor.allows('project.read', [a.projectId])})
        return dict(projects=[dict(id=k, name=v) for k, v in names.items()],
                    applications=apps, environments=envs, deliveries=deliveries)

    def operation(self, actor, application, ident):
        self.app(actor, application, "application.read")
        with self.repository.transaction() as records:
            operation = records.one(jobs, ident)
        if operation["applicationId"] != application:
            raise DomainError("not_found", "Operation not found in application")
        return operation

    def reconcile(self, actor, application, ident, key, *, expected_revision=None):
        app, env = self.environment(actor, application, ident, "application.deploy")
        idem = fingerprint([actor.user_id, app.id, env.id, "reconcile", key])
        with self.repository.transaction(write=True) as records:
            existing = records.by_key(idem)
            if existing:
                return existing
            state = records.environment(env.id)
            if state["operationId"] or state["needsAttention"]:
                if expected_revision is not None:
                    return None
                raise DomainError("conflict", "An environment operation is in progress")
            if not state["active"]:
                raise DomainError("conflict", "Environment has no active deployment")
            if expected_revision is not None and state["revision"] != expected_revision:
                return None
            operation = records.queue(app.id, actor.user_id, "reconcile", {}, idem, env.id)
            operation["sequence"] = state.get("sequence", 0) + 1
            records.save(jobs, operation["id"], operation)
            state.update(operationId=operation["id"], sequence=operation["sequence"])
            records.save_environment(state)
            return operation

    def configure(self, actor, application, ident, configuration, expected):
        app, env = self.environment(actor, application, ident, "application.deploy")
        actor.require("application.delivery.configure")
        self.dependencies.validate_settings(app, env, configuration)
        # Zone assignment uses the shared catalog transaction. Do it outside the
        # delivery write transaction, especially for SQLite local/test setups.
        if configuration.observabilityZoneId:
            self.dependencies.assign_observability(actor, app, configuration)
        with self.repository.transaction(write=True) as records:
            state = records.environment(env.id)
            if state["operationId"]:
                raise DomainError("conflict", "An environment operation is in progress")
            if expected != state["configurationRevision"]:
                raise DomainError(
                    "revision_mismatch", "Environment configuration changed"
                )
            state.update(
                configuration=configuration.model_dump(),
                configurationRevision=expected + 1,
            )
            records.save_environment(state)
            return state

    def enqueue_build(self, actor, application, key):
        app = self.app(actor, application, "application.deploy")
        idem = fingerprint([actor.user_id, app.id, "build", key])
        with self.repository.transaction() as records:
            previous = records.by_key(idem)
            if previous:
                return previous
        repo = self.catalog.one("repositories", app.repositoryId)
        commit = self.source.resolve(repo)
        with self.repository.transaction(write=True) as records:
            previous = records.by_key(idem)
            if previous:
                return previous
            snapshot = {
                "id": identifier("src"),
                "applicationId": app.id,
                "repositoryId": repo.id,
                "provider": repo.provider,
                "url": repo.url,
                "ref": repo.ref,
                "commitSha": commit,
                "createdAt": time.time(),
            }
            records.add(snapshots, snapshot["id"], snapshot, application=app.id)
            return records.queue(
                app.id, actor.user_id, "build", {"snapshotId": snapshot["id"]}, idem
            )

    def register_components(self, application, manifest):
        with self.catalog.transaction() as records:
            records.one("applications", application)
            existing = {
                s.key: s for s in records.all("services", application_id=application)
            }
            for key, component in manifest.components.items():
                if key in existing:
                    old = existing[key]
                    if (
                        old.source != "manifest"
                        or old.manifestPath != component.manifestPath
                    ):
                        raise DomainError(
                            "conflict", f"{key}: component conflicts with the catalog"
                        )
                    if old.discoveryStatus == "missing":
                        records.save(
                            "services",
                            old.model_copy(
                                update={
                                    "discoveryStatus": "present",
                                    "revision": old.revision + 1,
                                    "updatedAt": now(),
                                }
                            ),
                            application_id=application,
                            key=key,
                        )
                    continue
                timestamp = now()
                service = Service(
                    id=identifier("svc"),
                    applicationId=application,
                    key=key,
                    name=key,
                    source="manifest",
                    manifestPath=component.manifestPath,
                    sourcePath=component.manifestPath.rpartition("/")[0],
                    definition={"deliveryKind": component.kind},
                    revision=1,
                    createdAt=timestamp,
                    updatedAt=timestamp,
                )
                records.save(
                    "services", service, new=True, application_id=application, key=key
                )

    def reserved_capacity(self, records, hosts, environment, previous):
        active, pending = {}, {}
        previous_endpoints = []
        for state in records.all_environments():
            if state.get("active"):
                deployed = ActiveEnvironment.model_validate(state["active"])
                manifest = Manifest.model_validate(
                    records.one(releases, deployed.releaseId)["manifest"]
                )
                kind = self.catalog.one("environments", state["id"]).kind
                workloads = manifest.environments[kind].workloads
                for endpoint in deployed.instances:
                    resources = endpoint.resources or workload_resources(
                        manifest.components[endpoint.component],
                        workloads[endpoint.component],
                    )
                    active[endpoint.vpsId] = add(
                        active.get(endpoint.vpsId, ZERO), amount(resources)
                    )
                    if state["id"] == environment:
                        previous_endpoints.append(
                            endpoint.model_copy(update={"resources": resources})
                        )
            if state["id"] != environment:
                for host, quota in state.get("pendingReservations", {}).items():
                    pending[host] = add(
                        pending.get(host, ZERO),
                        (quota["cpu"], quota["memory"], quota["disk"]),
                    )
        for host in hosts:
            cpu, memory, disk = active.get(host.id, ZERO)
            remaining = (
                min(host.cpu, host.total_cpu - cpu)
                if host.total_cpu is not None
                else host.cpu,
                min(host.memory, host.total_memory - memory)
                if host.total_memory is not None
                else host.memory,
                min(host.disk, host.total_disk - disk)
                if host.total_disk is not None
                else host.disk - disk,
            )
            host.cpu, host.memory, host.disk = subtract(
                remaining, pending.get(host.id, ZERO)
            )
        if previous:
            previous = previous.model_copy(update={"instances": previous_endpoints})
        return hosts, previous

    def context(self, actor, records, app, env, release, state):
        if release["applicationId"] != app.id:
            raise DomainError("not_found", "Release not found in application")
        manifest = Manifest.model_validate(release["manifest"])
        declared = manifest.environments.get(env.kind)
        if not declared or not declared.enabled:
            raise DomainError(
                "conflict", "Environment is disabled in deploy.yaml for this release"
            )
        if not state["configuration"]:
            raise DomainError("conflict", "Configure placement and bindings first")
        config = TargetSettings.model_validate(state["configuration"])
        previous = (
            ActiveEnvironment.model_validate(state["active"])
            if state["active"]
            else None
        )
        services = {
            s.key: s.id
            for s in self.catalog.all("services", application_id=app.id)
            if s.discoveryStatus == "present"
        }
        if (
            manifest.components.keys() != declared.workloads.keys()
            or manifest.components.keys() - services.keys()
        ):
            raise DomainError(
                "conflict",
                "Release components are not synchronized with the application catalog",
            )
        services = {key: services[key] for key in manifest.components}
        capacity, versions = self.dependencies.inspect(
            actor, app, env, manifest, declared, config, services
        )
        capacity, previous = self.reserved_capacity(records, capacity, env.id, previous)
        return (
            manifest,
            declared,
            config,
            previous,
            services,
            capacity,
            fingerprint(
                [
                    app.revision,
                    env.revision,
                    state["revision"],
                    state["configurationRevision"],
                    release["id"],
                    versions,
                    services,
                ]
            ),
        )

    def plan(self, actor, application, ident, release_id, rollback, compatible):
        app, env = self.environment(actor, application, ident, "application.deploy")
        with self.repository.transaction(write=True) as records:
            state = records.environment(env.id)
            if state["operationId"] or state["needsAttention"]:
                raise DomainError(
                    "conflict",
                    "Environment already has an operation or requires reconciliation",
                )
            release = records.one(releases, release_id)
            if release["applicationId"] != app.id:
                raise DomainError("not_found", "Release not found in application")
            if rollback and not self.successful_release(
                records, app.id, env.id, release_id
            ):
                raise DomainError(
                    "conflict",
                    "Rollback requires a previously successful release in this environment",
                )
            previous = (
                ActiveEnvironment.model_validate(state["active"])
                if state["active"]
                else None
            )
            errors, assignments, reservations, services, signature = [], [], {}, {}, ""
            try:
                manifest, declared, _, previous, services, capacity, signature = (
                    self.context(actor, records, app, env, release, state)
                )
                if previous and not compatible:
                    active = Manifest.model_validate(
                        records.one(releases, previous.releaseId)["manifest"]
                    )
                    if any(
                        dep.migrations
                        for m in (manifest, active)
                        for c in m.components.values()
                        for dep in c.resources.values()
                    ):
                        raise DomainError(
                            "conflict",
                            "Confirm PostgreSQL schema compatibility with both releases",
                        )
                assignments, reservations = placement(
                    manifest,
                    declared,
                    capacity,
                    previous.instances if previous else (),
                    include_reservations=True,
                )
            except DomainError as exc:
                errors.append(str(exc))
            plan = Plan(
                id=identifier("plan"),
                applicationId=app.id,
                environmentId=env.id,
                releaseId=release_id,
                baseRevision=state["revision"],
                configurationRevision=state["configurationRevision"],
                fingerprint=signature,
                previous=previous,
                placement=assignments,
                services=services,
                reservations=reservations,
                errors=errors,
                expiresAt=time.time() + 600,
                rollback=rollback,
                schemaCompatible=compatible,
            )
            records.add(plans, plan.id, plan.model_dump(), application=app.id)
            return plan

    @staticmethod
    def successful_release(records, application, environment, release):
        return any(
            job["environmentId"] == environment
            and job["status"] == "succeeded"
            and job["kind"] in {"deploy", "rollback"}
            and job["result"]["releaseId"] == release
            for job in records.list(jobs, application, limit=1000)
        )

    def confirm(self, actor, application, ident, plan_id, key):
        app, env = self.environment(actor, application, ident, "application.deploy")
        idem = fingerprint([actor.user_id, app.id, env.id, "deployment", key])
        with self.repository.transaction(write=True) as records:
            previous = records.by_key(idem)
            if previous:
                if previous["request"]["planId"] != plan_id:
                    raise DomainError(
                        "conflict", "Idempotency-Key belongs to another plan"
                    )
                return previous
            plan = Plan.model_validate(records.one(plans, plan_id))
            if (plan.applicationId, plan.environmentId) != (app.id, env.id):
                raise DomainError("not_found", "Plan not found in environment")
            state = records.environment(env.id)
            if state["operationId"] or state["needsAttention"]:
                raise DomainError(
                    "conflict",
                    "Environment already has an operation or requires reconciliation",
                )
            if plan.errors or plan.expiresAt <= time.time():
                raise DomainError("conflict", "Create a new deployable plan")
            release = records.one(releases, plan.releaseId)
            _, _, _, _, _, capacity, signature = self.context(
                actor, records, app, env, release, state
            )
            if signature != plan.fingerprint:
                raise DomainError(
                    "revision_mismatch", "Environment inputs changed; create a new plan"
                )
            capacity = {
                host.id: (host.cpu, host.memory, host.disk) for host in capacity
            }
            for host, quota in plan.reservations.items():
                if not fits(
                    (quota.cpu, quota.memory, quota.disk), capacity.get(host, ZERO)
                ):
                    raise DomainError(
                        "conflict", "VPS quotas changed; create a new deployment plan"
                    )
            operation = records.queue(
                app.id,
                actor.user_id,
                "rollback" if plan.rollback else "deploy",
                {"planId": plan.id},
                idem,
                env.id,
            )
            operation["sequence"] = state.get("sequence", 0) + 1
            records.save(jobs, operation["id"], operation)
            state.update(
                operationId=operation["id"],
                sequence=operation["sequence"],
                pendingReservations={
                    host: quota.model_dump()
                    for host, quota in plan.reservations.items()
                },
            )
            records.save_environment(state)
            return operation

    def recover(self, actor, application, identity, key):
        self.app(actor, application, "application.deploy")
        idem = fingerprint([actor.user_id, application, identity, "recover", key])
        with self.repository.transaction(write=True) as records:
            existing = records.by_key(idem)
            if existing:
                return existing
            failed = records.one(jobs, identity)
            if failed["applicationId"] != application or not failed["environmentId"]:
                raise DomainError("not_found", "Deployment operation not found")
            environment = failed["environmentId"]
            state = records.environment(environment)
            if (
                failed["status"] != "needs_attention"
                or not state["needsAttention"]
                or state["operationId"] != identity
            ):
                raise DomainError("conflict", "Operation does not require recovery")
            original = (
                failed["request"]["operationId"]
                if failed["kind"] == "recover"
                else identity
            )
            operation = records.queue(
                application,
                actor.user_id,
                "recover",
                {"operationId": original},
                idem,
                environment,
            )
            operation["sequence"] = state.get("sequence", 0) + 1
            records.save(jobs, operation["id"], operation)
            state.update(operationId=operation["id"], sequence=operation["sequence"])
            records.save_environment(state)
            return operation
